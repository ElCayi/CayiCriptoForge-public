"""Congela la configuración elegida: la fija en un archivo de git, sellado, antes de incubarla.

    configs/frozen/<id>.json         la config pedida (las reglas, no los valores que la
                                     estrategia resolvió con los datos), sus hashes, el juicio de
                                     su familia y las reglas de su incubación
    configs/frozen/<id>.<tsa>.tsr    el sello de su sha256 de cada TSA (timestamp.py)

Su id (`trials.new_id` con su nombre y la hora de congelar) es su identidad en todo: el archivo,
los sellos, el evento `freeze` y `require`. Nunca se repite: el nombre, sí, cuando `recover`
congela otra vez una huérfana.

`freeze` hace un commit local con todo. El sello es el testigo externo de que la config existía
antes que los datos con los que se la juzga: la incubación (otra ronda) empezará en la barra
siguiente al sello más tardío. Sin al menos un sello, no congela. Por qué y reglas, en
docs/backtest.md.

Se congela con `python -m cayiforge.backtest freeze`. Una congelada que quedó sin su evento
(una huérfana) se recupera con `python -m cayiforge.backtest freeze --recover <id>` (`recover`).
"""

import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from cayiforge.backtest import (
    attempts,
    hl_rules,
    judge,
    margin,
    selection,
    stops,
    store,
    timestamp,
    trials,
)
from cayiforge.backtest.config import Data

FROZEN = trials.FROZEN  # las congeladas
# Cuántos días incuba una congelada: 182 en todo intervalo, también en uno sin
# línea aquí. La prueba mide días de calendario, y el intervalo no entra en ella. Acortar uno solo
# en un commit anterior a su primera prueba, nunca con una candidata delante (docs/backtest.md).
INCUBATION_DAYS = {"15m": 182, "4h": 182}
DEFAULT_INCUBATION_DAYS = 182
# El tope de huecos de la incubación, en % de sus minutos.
# Se sella como un entero de minutos, calculado con enteros (`gap_rule`).
MAX_GAP_PERCENT = 2
STRATEGIES = "cayiforge.strategies"  # el único paquete cuyas estrategias se congelan
# Los motivos de parada que son la regla de la propia estrategia (su código, lo de antes de ": "):
# acabar así es su diseño. Cualquier otro, también uno nuevo que no esté aquí, dice que dejó de
# operar por un problema, y su run no se congela (`stopped`).
STOPS_BY_DESIGN = ("out of range",)
NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")  # un nombre de archivo, nunca una ruta
SNAPSHOTS = trials.SNAPSHOTS  # las fotos del registro
SNAPSHOT_LOG = f"{timestamp.SNAPSHOT_DIR}/{trials.LOG}"  # dónde guarda la foto el registro
FREEZE = "python -m cayiforge.backtest freeze"  # el comando que congela
# Lo que `git revert` escribe en su mensaje, con el commit que revierte.
REVERTS = re.compile(r"^This reverts commit ([0-9a-f]{40}|[0-9a-f]{64})\.$", re.MULTILINE)


def freeze(
    run_id: str,
    name: str,
    repo: Path = store.REPO,
    registry: Path | None = None,
    catalog: str = Data.catalog,
    post: timestamp.Request | None = None,
) -> Path:
    """Congela la prueba de `run_id` con el nombre `name`, la sella y hace un commit local con ella.

    Le da un id nuevo (`trials.new_id`), con el que se escriben su archivo y sus sellos.

    Con un sello de una sola TSA, congela y avisa: el otro ya no se puede añadir. Sin ninguno (sin
    red, por ejemplo), no congela: una congelada sin sello fijaría una M que ningún
    testigo fecha.

    :param repo: el checkout donde se escribe y se commitea (los tests usan otro).
    :param registry: el directorio del registro de pruebas; por defecto, el común del worktree
        principal (los tests usan otro).
    :param catalog: el catálogo con que tuvo que simularse, relativo a `repo`; por defecto, el de
        los datos de verdad (los tests usan otro).
    :param post: cómo se piden los sellos (los tests no salen a la red).
    :returns: el archivo escrito.
    :raises SystemExit: si se niega, con el motivo: el nombre no vale, no hay openssl, no es la rama
        `main` del worktree principal, el registro no es el común, su cadena está rota, no sale de
        su última foto (o no hay ninguna) o no llega a una congelada anterior (o una no se puede
        leer), el árbol tiene cambios, ya hay una congelada con ese nombre (o, sin que pase nunca,
        con su id: un archivo o un evento `freeze`), git no tiene identidad con que commitear, su
        familia es de demostración, el run no tiene un resultado `ok`, se repitió desde el
        config.json de un run o hay uno más nuevo de la misma prueba, la prueba ya está congelada o
        ya se incubó (salvo que no arrancara o que acabara sin veredicto por huecos: `incubated`),
        una familia de demostración también la cuenta o lanzó su misma config, otra que la cuenta
        tiene un listón más alto (más M, o la misma y más varianza), su familia tiene fallos de
        simulación sin repetir, su estrategia está fuera de `cayiforge.strategies` o de git, se
        simuló con otro catálogo (ella u otra prueba de su familia), el simulador o la estrategia ya
        no son los de ese resultado, otra prueba de su familia cuenta con un resultado con otros
        supuestos, dejó límites atravesadas sin llenar (o no lo dice), se le rechazaron órdenes por
        margen o su estrategia se paró por un problema (o no lo dice), su DSR no llega al listón,
        ninguna TSA da un sello válido, el registro o este reloj llevan una fecha muy posterior al
        sello (`recorded_late`) o HEAD se movió mientras sellaba (`commit_files`). Si al acabar la
        incubación la rechazaría, lo dice (`incubation_refuses`).
    """
    check_name(name)
    timestamp.openssl()  # sin él no hay sello: mejor negarse antes de juzgar nada
    root = check_where(repo, registry)
    if git("status", "--porcelain", repo=repo):
        raise SystemExit("the tree has changes: commit them before freezing")
    log = trials.read(root)
    if taken := name_taken(name, repo, run_id, log):
        raise SystemExit(taken)
    check_identity(repo, "nothing frozen")  # antes de pedir los sellos (revisor-b del paso 0, M-B)
    trial, family, dsr, earlier = assess(run_id, repo, root, catalog, log)
    for warning in (*family.warnings, *turns_warnings(trial.result)):
        print(f"warning: {warning}", file=sys.stderr)
    # Med-1 = a: solo se dice, con la fecha; no se niega.
    print(f"warning: {measured(hl_rules.current(), pd.Timestamp.now(tz='UTC'))}", file=sys.stderr)

    commit = git("rev-parse", "HEAD", repo=repo)
    at = pd.Timestamp.now(tz="UTC")  # reloj local: el ancla es el sello
    frozen_id = trials.new_id(name, at)
    path = repo / FROZEN / f"{frozen_id}.json"
    if taken := id_taken(path, repo, log):
        raise SystemExit(taken)
    frozen = record(trial, family, dsr, frozen_id, name, at, commit, log.head, earlier)
    content = (json.dumps(frozen, indent=2, ensure_ascii=False) + "\n").encode()
    stamps, failures = timestamp.request(content, timestamp.TSAS, post)
    if not stamps:
        raise SystemExit(
            f"no timestamp for {name}, so nothing frozen: {'; '.join(failures)}. Try again later"
        )
    if late := recorded_late(root, log.head, timestamp.latest_stamp(content, stamps)):
        raise SystemExit(late)
    shown = judge.dsr_text(dsr)  # truncado: el mismo que acaba de pasar la comprobación
    message = f"congela {frozen_id}: {family.name}, DSR {shown} con M = {family.m_with_pending}"
    files = {path: content} | {timestamp.stamp_path(path, t): r for t, r in stamps.items()}
    commit_files(repo, files, message, commit)
    # Pegado al commit: sin nada entre medias, salvo leer HEAD (Mejora Continua, run 35, Fz-d).
    rel = str(path.relative_to(repo))
    trials.append(
        {
            "event": "freeze",
            "id": frozen_id,  # su identidad (`timestamp.id_freezes`)
            "name": name,
            "run_id": run_id,
            "trial_key": trial.key,
            "file": rel,
            "sha256": timestamp.sha256(content),  # lo que escribió: `timestamp.freeze_event`
            # Y cada sello: uno sustituido, añadido o quitado después (`timestamp.stamps_changed`).
            "stamps": {t: timestamp.sha256(r) for t, r in stamps.items()},
            "commit": git("rev-parse", "HEAD", repo=repo),
            "family_stats": frozen["family"],
            "dsr": dsr,
        },
        root,
    )
    for failure in failures:
        print(
            f"warning: not stamped by {failure}. {frozen_id} is frozen with one timestamp, and "
            "the other cannot be added later",
            file=sys.stderr,
        )
    try:
        refused = incubation_refuses(path, root, repo)
    except BaseException as exc:
        exc.add_note(f"{frozen_id} is frozen, with its event: only its last check was cut short")
        raise
    if refused:
        print(refused, file=sys.stderr)
    return path


def incubation_next(path: Path, root: Path) -> str | None:
    """Dice, tras congelar `path`, cuándo empieza su incubación y qué hacer si se corta su banda.

    Lo imprime la línea de comandos antes de calcular la banda (Inc-8 = a, la forma (ii)): si se
    corta, la congelada ya está hecha y `incubate` la reanuda, con su cabecera apuntada antes de
    `start` + `timestamp.BAND_LATE`.

    :param root: el directorio del registro.
    :returns: el texto, o None si la incubación la rechazaría (`incubation_refuses` ya lo dijo).
    """
    try:
        stamps = accepted(path, root, path.resolve().parents[len(FROZEN.parts)])
    except SystemExit:
        return None
    bar = json.loads(path.read_text())["config"]["data"]["bar"]
    start = timestamp.first_bar(stamps, bar)
    deadline = start + timestamp.BAND_LATE
    return (
        f"frozen as {path.stem}; its incubation starts at {start:%Y-%m-%d %H:%M} UTC\n"
        "next, its band, now: an hour or two of CPU (do not --pull until it is recorded)\n"
        f"if this is cut short: python -m cayiforge.backtest incubate {path.stem}\n"
        f"  resumes it, and has to start by {deadline:%Y-%m-%d %H:%M} UTC; later, this frozen "
        "cannot incubate and has to be frozen again"
    )


def recorded_late(root: Path, head: str | None, latest: pd.Timestamp) -> str | None:
    """Dice si la incubación rechazaría por su fecha la congelada que aún no se ha escrito.

    Lo que mirará `timestamp.backdated` entre `head`, la cabeza del registro que se leyó para
    juzgarla, y su evento: lo apuntado mientras sellaba (runs de otros carriles o del panel,
    legítimos) y el propio evento, con la hora de ahora. Si un evento o este reloj van más de
    `timestamp.LATE` por delante del sello, `freeze` se niega antes de escribir nada: una
    congelada escrita así no incubaría nunca.

    :param root: el directorio del registro.
    :param latest: la hora de su sello más tardío.
    :returns: el motivo para negarse, o None.
    """
    log = trials.read(root)
    if log.problems or (head is not None and head not in log.hashes):
        return (
            f"the registry {root} changed while stamping (its chain broke, or it lost the head "
            "it was judged with), so nothing frozen: look at it before freezing again"
        )
    start = log.hashes.index(head) + 1 if head is not None else 0
    now = pd.Timestamp.now(tz="UTC")
    found = timestamp.late([*log.events[start:], {"at": now.isoformat()}], latest)
    if found is None:
        return None
    n, at = found
    ahead = f"more than {timestamp.minutes(timestamp.LATE)} after the latest stamp ({latest})"
    refuse = "so its incubation would refuse it (`timestamp.backdated`): nothing frozen"
    if start + n == len(log.events):
        return (
            f"the clock of this machine ({now}) is {ahead}, {refuse}. Set the clock right (NTP) "
            "and freeze again"
        )
    return (
        f"line {start + n + 1} of the registry, recorded while stamping, is dated {at}, "
        f"{ahead}, {refuse}. Look at the clock of this machine (NTP) and freeze again"
    )


def incubation_refuses(path: Path, root: Path, repo: Path) -> str | None:
    """Dice, alto, si la incubación rechazaría la congelada `path` que `freeze` acaba de escribir.

    Lo que mira la incubación antes de nada (`accepted`). No debería pasar: `commit_files` se
    niega si HEAD se movió mientras sellaba, pero otro commit en los milisegundos entre su `git
    commit` y leer HEAD para el evento aún la dejaría fuera (revisor del paso 1, M-1). Ya está
    congelada y con su evento: solo se avisa, para no descubrirlo al arrancar la incubación.

    :param root: el directorio del registro.
    :param repo: el checkout donde se congeló.
    :returns: el aviso, o None si la incubación la acepta.
    """
    try:
        accepted(path, root, repo)
    except SystemExit as exc:
        return (
            f"ERROR: {path.stem} is frozen, with its event, but its incubation would refuse it: "
            f"{exc.code}"
        )
    return None


def accepted(path: Path, root: Path, repo: Path) -> list[timestamp.Stamp]:
    """Devuelve los sellos válidos de la congelada `path` si la incubación la aceptaría.

    Lo que `incubate` mira de ella antes de nada: `timestamp.require`, y que sus intentos
    anteriores sellados siguen siendo los de la cadena de la incubación (`attempts.changed`,
    Inc-10).

    :param root: el directorio del registro.
    :param repo: su checkout, en cuyo git están las fotos del registro y los intentos anteriores.
    :raises SystemExit: si la rechazaría, con por qué.
    """
    stamps = timestamp.require(path, root)
    frozen = json.loads(path.read_bytes())
    if problem := attempts.changed(frozen, trials.read(root).events, root, repo):
        raise SystemExit(problem)
    return stamps


def assess(
    run_id: str,
    repo: Path,
    root: Path,
    catalog: str,
    log: trials.Registry,
    skip: str | None = None,
) -> tuple[judge.Trial, judge.Family, float, attempts.History]:
    """Juzga si `run_id` se puede congelar: el registro, la prueba y su familia (`freeze`).

    Y sus intentos anteriores (Inc-10 = a'): las veces que la prueba ya se congeló y cómo acabó
    cada una (`attempts.history`). Una congelada sin veredicto por huecos que sigue en el árbol
    no cuenta como "ya congelada" (`once`).

    :param root: el directorio del registro.
    :param catalog: el de los datos de verdad, relativo a `repo`.
    :param skip: el id de una congelada que no cuenta como tal, la huérfana que `recover` va a
        revertir.
    :returns: la prueba, su familia, su DSR con la M de congelar y sus intentos anteriores.
    :raises SystemExit: con el motivo de la primera comprobación que no pasa.
    """
    refuse(registry_checks(repo, log, root))
    simulator = trials.simulator_sha256()
    judged = judge.families(log, root, simulator)
    trial, family = candidate(log, run_id, root, judged)
    earlier = attempts.history(trial.key, log.events, root, repo)
    frozen_keys = frozen_trials(repo, skip={*earlier.void_ids, *([skip] if skip else [])})
    demos = demo_launches(log.events, runs=main_worktree(repo) / "runs", repo=repo, registry=root)
    refuse(
        [
            *trial_checks(
                trial, family, judged, repo / catalog, simulator, frozen_keys, demos=demos
            ),
            incubated(earlier, pd.Timestamp.now(tz="UTC")),
        ]
    )
    dsr = dsr_with_pending(trial, family)
    assert dsr is not None  # si no, trial_checks se habría negado
    return trial, family, dsr, earlier


def recover(
    target: str,
    repo: Path = store.REPO,
    registry: Path | None = None,
    catalog: str = Data.catalog,
    post: timestamp.Request | None = None,
) -> Path:
    """Revierte la congelada huérfana `target` y congela otra vez su run con el mismo nombre.

    Con un id nuevo: el de la huérfana no se repite. `target` es su id o, si solo una huérfana
    tiene ese nombre, su nombre (`orphan_named`).

    Una huérfana es la que quedó en git sin su evento `freeze`: un `freeze` cortado entre el
    commit y el evento. Nunca
    incubaría (`timestamp.require` se niega), y el evento no se apunta a mano. Lo lanza Cayi,
    nunca se dispara solo tras un fallo: con la línea quizá ya escrita en el registro, deshacer
    solo podría dejar un evento sin archivo (Mejora Continua, run 35, Fz-c).

    Comprueba que es de verdad una huérfana (`orphan_commit`) y que su run se puede congelar
    (`assess`, sin contarla a ella), y solo entonces hace el `git revert` de su commit y llama a
    `freeze`, que lo comprueba todo otra vez: sellos nuevos, así que empieza más tarde. Al acabar
    lo dice: qué commit revirtió, dónde la congeló y su primera barra (revisor del paso 0, m-7).

    :returns: el archivo escrito.
    :raises SystemExit: si se niega, con por qué (también si git no tiene identidad, o si el
        revert falla: entonces deshace lo que dejó, `undo_revert`); si `freeze` se niega tras
        revertir, lo dice, y
        con qué comando congelarla cuando se arregle (`after_revert`). Si ya no existe porque un
        `recover` anterior se cortó tras revertir, con ese comando (`refreeze`).
    :raises BaseException: un Ctrl-C u otro fallo al revertir o en `freeze` tras revertir, tal
        cual, con una nota (`add_note`) que dice lo que queda y cómo seguir, como una negativa.
    """
    if not NAME.fullmatch(target):
        raise SystemExit(f"{target!r} is neither the id nor the name of a frozen config")
    timestamp.openssl()
    root = check_where(repo, registry)
    if git("status", "--porcelain", repo=repo):
        raise SystemExit("the tree has changes: commit them before recovering, nothing reverted")
    log = trials.read(root)
    frozen_id = target if trials.ID.fullmatch(target) else orphan_named(target, repo, log)
    path = repo / FROZEN / f"{frozen_id}.json"
    rel = path.relative_to(repo)
    if not path.exists():
        raise SystemExit(
            f"{rel} does not exist: there is nothing to recover{refreeze(path, repo, log)}"
        )
    commit, run_id, name = orphan_commit(path, repo, log)
    # Lo que `freeze` miraría del nombre tras revertir, antes: si se negara, quedaría revertida
    # (revisor de Fn-1, M-1). Sin contarla a ella, que el revert quita.
    check_name(name)
    if taken := name_taken(name, repo, run_id, log, skip=frozen_id):
        raise SystemExit(f"freezing it again would be refused: {taken}; nothing reverted")
    assess(run_id, repo, root, catalog, log, skip=frozen_id)
    check_identity(repo, "nothing reverted")
    head = git("rev-parse", "HEAD", repo=repo)
    try:
        git("revert", "--no-edit", commit, repo=repo)
    except BaseException as exc:
        # Un fallo o un Ctrl-C a medias del revert: lo deshace, salvo si HEAD se movió.
        if isinstance(exc, subprocess.CalledProcessError):
            why = "; ".join(exc.stderr.strip().splitlines())
            failed = f"git revert {commit[:12]} failed ({why})"
        else:
            failed = f"git revert {commit[:12]} was cut short ({type(exc).__name__})"
        if current_head(repo) != head:
            look = "look at `git log` and `git status` before anything else"
            said = f"{failed}, but HEAD moved: {look}"
        else:
            said = f"{failed}: {undo_revert(path, repo)}"
        if isinstance(exc, subprocess.CalledProcessError):
            raise SystemExit(said) from exc
        exc.add_note(said)
        raise
    reverted: str | None = None  # el commit del revert, si se llegó a leer
    try:
        # Dentro: un Ctrl-C al leerlo también tiene que decir cómo seguir (revisor-b, m-4).
        reverted = git("rev-parse", "HEAD", repo=repo)
        written = freeze(run_id, name, repo, registry, catalog, post)
    except SystemExit as exc:
        why = f"freezing it again was refused: {exc.code}"
        raise SystemExit(after_revert(path, repo, reverted, run_id, name, why)) from exc
    except BaseException as exc:
        # Un Ctrl-C, o un fallo que no es una negativa: sin esto quedaría revertida y sin camino
        # (revisor del paso 0, M-1). Lo apunta en la excepción y la deja subir: la línea de
        # comandos (__main__.recover) lo dice al final y sale con 130, y fuera de ella, el
        # traceback acaba con ello (revisor-b, m-5).
        why = f"freezing it again was cut short ({type(exc).__name__})"
        exc.add_note(after_revert(path, repo, reverted, run_id, name, why))
        raise
    again = written.relative_to(repo)
    try:
        # Con los sellos que acepta la incubación (`require`), no con todos los guardados.
        bar = json.loads(written.read_text())["config"]["data"]["bar"]
        closes = timestamp.first_bar(timestamp.require(written, root), bar)
        first = f"closes {closes:%Y-%m-%d %H:%M} UTC"
    except SystemExit as exc:
        first = f"unknown: the incubation would refuse it ({exc.code})"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # Ya congelada y con su evento: no leer la barra no la deshace.
        first = f"unknown ({type(exc).__name__}: {exc})"
    except BaseException as exc:
        # Un Ctrl-C aquí: la línea de comandos diría "nothing reverted", y ya está hecho todo
        # (revisor de Cli-1, m-2).
        exc.add_note(f"reverted {reverted[:12]}, frozen again as {again}, with its event; first "
                     "bar unknown")  # fmt: skip
        raise
    print(f"reverted {reverted[:12]}, frozen again as {again}, first bar {first}")
    return written


def orphan_named(name: str, repo: Path, log: trials.Registry) -> str:
    """Busca la única huérfana que se llama `name` y devuelve su id (`recover` con un nombre).

    Una huérfana, aquí: ningún evento `freeze` con su id; `orphan_commit` lo comprueba todo
    después. Con varias no elige: las lista con su id. Sin prefijos. Solo una
    puede quedarse el nombre (`name_taken`, Cayi, Fn-2 = a, 2026-12-04).

    :raises SystemExit: si no hay ninguna o hay más de una; nada revertido.
    """
    named = [p for p, f in frozen_files(repo) if f is not None and f.get("name") == name]
    orphans = [p.stem for p in named if not timestamp.id_freezes(p.stem, log)]
    if len(orphans) == 1:
        return orphans[0]
    if orphans:
        listed = ", ".join(orphans)
        raise SystemExit(
            f"{len(orphans)} orphans are named {name} ({listed}), and only one can keep the name: "
            "revert the others by hand (`git revert` of their commit) and freeze their runs with "
            f"another name, then recover that one with `{timestamp.RECOVER} <id>`. Nothing "
            "reverted"
        )
    with_event = f" ({', '.join(p.stem for p in named)} has its freeze event)" if named else ""
    raise SystemExit(
        f"no orphan is named {name} in {FROZEN}{with_event}: nothing to recover. A `--recover` "
        "cut after reverting gives its id, which is also in the subject of its revert commit "
        '(`git log`: Revert "congela <id>: …"): run it with that id'
    )


def undo_revert(path: Path, repo: Path) -> str:
    """Deshace lo que deja en el árbol un `git revert` de la huérfana `path` que no commiteó.

    Si falla al commitear (sin identidad, o una firma que falla), git deja los borrados
    preparados y sin REVERT_HEAD, así que `--abort` no hace nada: commitearlos dejaría la
    huérfana revertida sin congelar (revisor-b del paso 0, M-B). Se restauran desde HEAD su .json
    y sus sellos, los únicos que toca el revert (`orphan_commit`), y se mira qué queda.

    :returns: lo que queda: "nothing reverted, tree restored", o qué cambios y con qué se quitan.
    """
    rels = own_files(path, repo)
    with contextlib.suppress(subprocess.CalledProcessError):
        git("revert", "--abort", repo=repo)
    restore = ["restore", "--source=HEAD", "--staged", "--worktree", "--", *rels]
    with contextlib.suppress(subprocess.CalledProcessError):
        git(*restore, repo=repo)
    try:
        left = git("status", "--porcelain", repo=repo)
    except subprocess.CalledProcessError:
        left = "(git status failed)"
    if not left:
        return "nothing reverted, tree restored"
    return (
        f"nothing reverted, but the tree still has changes ({'; '.join(left.splitlines())}). "
        f"Undo them with `git {' '.join(restore)}` (and the revert with `git revert --abort` if "
        "one is in progress) before trying again"
    )


def own_files(path: Path, repo: Path) -> list[str]:
    """Lista, relativos a `repo`, el .json de la congelada `path` y los sellos que tiene en HEAD."""
    own = [path] + [timestamp.stamp_path(path, t) for t in timestamp.TSAS]
    rels = [str(p.relative_to(repo)) for p in own]
    listed = git_bytes(repo, "ls-tree", "-r", "--name-only", "HEAD", "--", *rels)
    return (listed or b"").decode().splitlines() or rels[:1]


def check_identity(repo: Path, nothing: str) -> None:
    """Comprueba que git tiene con qué firmar un commit en `repo`: su autor y su committer.

    Sin identidad, el commit falla después de pedir los sellos (`freeze`) o de preparar el revert
    (`recover`; revisor-b del paso 0, M-B). Mejor negarse antes.

    :param nothing: lo que no se ha hecho, para el mensaje.
    :raises SystemExit: si git no la tiene.
    """
    for ident in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        try:
            git("var", ident, repo=repo)
        except subprocess.CalledProcessError as exc:
            # De su explicación, solo el porqué: la última línea.
            why = (exc.stderr.strip().splitlines() or [str(exc.returncode)])[-1]
            raise SystemExit(
                f"git has no identity to commit with ({why}): set user.name and user.email in "
                f"the git config, {nothing}"
            ) from exc


def after_revert(
    path: Path, repo: Path, reverted: str | None, run_id: str, name: str, why: str
) -> str:
    """Dice qué deja `recover` cuando `freeze` no acaba tras revertir la huérfana, y qué hacer.

    `freeze` llegó a commitear si HEAD se movió desde el revert y su commit añade una congelada de
    ese run con ese nombre, con un id nuevo (`committed_again`): si no apuntó el evento, es otra
    huérfana, y `RECOVER` con ese id la recupera (o se niega, si sí lo apuntó). Si no, nada
    congelado: el comando de `freeze`, y si quedaron en el árbol archivos de congeladas sin
    commitear, que hay que quitarlos antes. No basta con que exista un .json (revisor-b del paso 0,
    m-3).

    :param path: la huérfana revertida.
    :param reverted: el commit del revert, o None si no se llegó a leer.
    :param name: su nombre, con el que se congela otra vez.
    :param why: por qué no acabó.
    """
    which = f" ({reverted[:12]})" if reverted else ""
    moved = reverted is None or current_head(repo) != reverted
    again = committed_again(repo, run_id, name) if moved else None
    if again is not None:
        return (
            f"{path.stem} was reverted{which} and frozen again as {again}, but {why}. Run "
            f"`{timestamp.RECOVER} {again}`: it recovers it if its freeze event was not recorded, "
            "and refuses if it was"
        )
    left = uncommitted(repo)
    still = (
        f" ({' '.join(left)} {'is' if len(left) == 1 else 'are'} still in the tree, not "
        f"committed: look at `git status` and delete {'it' if len(left) == 1 else 'them'} first)"
        if left
        else ""
    )
    return (
        f"{path.stem} was reverted{which}, but {why}. Once that is fixed, freeze it with "
        f"`{FREEZE} {run_id} --name {name}`{still}"
    )


def committed_again(repo: Path, run_id: str, name: str) -> str | None:
    """Busca la congelada de `run_id` con el nombre `name` que añade el commit de HEAD: su id.

    La que deja un `freeze` de `recover` que commiteó y no acabó (`after_revert`).
    """
    listed = git_bytes(
        repo, "diff-tree", "--no-commit-id", "-r", "--name-only", "--diff-filter=A", "HEAD", "--",
        str(FROZEN),
    )  # fmt: skip
    for rel in (listed or b"").decode().splitlines():
        if not rel.endswith(".json"):
            continue
        try:
            frozen = json.loads(git_bytes(repo, "show", f"HEAD:{rel}") or b"")
        except json.JSONDecodeError:
            continue
        if isinstance(frozen, dict) and (frozen.get("run_id"), frozen.get("name")) == (
            run_id,
            name,
        ):
            return Path(rel).stem
    return None


def uncommitted(repo: Path) -> list[str]:
    """Lista los archivos de congeladas que hay en el árbol de `repo` sin commitear."""
    listed = git_bytes(repo, "status", "--porcelain", "--untracked-files=all", "--", str(FROZEN))
    return [line[3:] for line in (listed or b"").decode().splitlines()]


def refreeze(path: Path, repo: Path, log: trials.Registry) -> str:
    """Dice cómo congelar otra vez una huérfana que `recover` revirtió sin llegar a congelarla.

    Solo si el registro no tiene ningún evento `freeze` con su id y el último commit que toca
    su .json es un revert que lo borra, del commit que lo añadió, y deja el árbol como antes de él:
    lo que había justo antes del borrado es lo mismo que lo que añadió ese commit (revisor-b del
    paso 0, m-2; un mensaje "This reverts commit" solo no basta, se escribe a mano). Es decir, un
    `recover` cortado tras revertir. El run y el nombre, del .json revertido: se congela con el
    mismo nombre y un id nuevo. Si su run ya está congelado otra vez, dónde, y si esa tampoco tiene
    su evento, su comando de `--recover` (revisor de Fn-1, m-2). Si se congeló después del commit
    revertido y ya no está (o no se cumple lo anterior), nada: no se sabe qué pasó. Un evento de
    ese run anterior a él (una congelada legítima revertida a mano antes) no lo calla (m-3).

    :returns: lo que añadir al mensaje de que no existe, o "".
    """
    rel = str(path.relative_to(repo))
    if timestamp.id_freezes(path.stem, log):
        return ""
    last = (git_bytes(repo, "log", "-1", "--format=%H", "HEAD", "--", rel) or b"").decode().strip()
    if not last:
        return ""
    body = (git_bytes(repo, "log", "-1", "--format=%B", last) or b"").decode()
    found = REVERTS.search(body)
    deleted = git_bytes(
        repo, "diff-tree", "--no-commit-id", "-r", "--name-status", "--diff-filter=D", last, "--",
        rel,
    )  # fmt: skip
    if not found or (deleted or b"").decode().strip() != f"D\t{rel}":
        return ""
    reverted = found[1]
    added = git_bytes(repo, "log", "-1", "--format=%H", "--diff-filter=A", reverted, "--", rel)
    before = git_bytes(repo, "rev-parse", "-q", "--verify", f"{last}^1:{rel}")
    content = git_bytes(repo, "show", f"{reverted}:{rel}")
    blob = git_bytes(repo, "rev-parse", "-q", "--verify", f"{reverted}:{rel}")
    if (added or b"").decode().strip() != reverted or content is None:
        return ""
    if before is None or before != blob:
        return ""
    try:
        frozen = json.loads(content)
        run_id, name = frozen["run_id"], frozen["name"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return ""
    if not isinstance(run_id, str) or not trials.ID.fullmatch(run_id):
        return ""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        return ""
    # Su run, congelado otra vez con otro id: por un `recover` que acabó (o se cortó), o a mano.
    again = next((p for p, f in frozen_files(repo) if f and f.get("run_id") == run_id), None)
    if again is not None:
        where = f". Its run is frozen again as {again.relative_to(repo)}"
        if timestamp.id_freezes(again.stem, log):
            return where
        return f"{where}, which has no freeze event either: run `{timestamp.RECOVER} {again.stem}`"
    if any(
        e["event"] == "freeze" and e.get("run_id") == run_id and not before_it(repo, e, reverted)
        for e in log.events
    ):
        return ""  # se congeló otra vez después y ya no está: no se sabe qué pasó
    # "El que la añadió" y no "el que la congeló": puede ser un "Reapply" (revisor-b, m-2).
    return (
        f". Its last commit ({last[:12]}) reverts the one that added it ({reverted[:12]}), and "
        f"the registry has no freeze event of {path.stem}: freeze it with "
        f"`{FREEZE} {run_id} --name {name}`"
    )


def before_it(repo: Path, event: dict, commit: str) -> bool:
    """Dice si el evento `freeze` `event` es de antes de `commit`: el suyo es un ancestro.

    Si no se sabe (sin commit, o uno que este repo no tiene), no (`refreeze`, lo pesimista).
    """
    own = event.get("commit")
    if not isinstance(own, str) or not trials.COMMIT.fullmatch(own):
        return False
    return git_bytes(repo, "merge-base", "--is-ancestor", own, commit) is not None


def orphan_commit(path: Path, repo: Path, log: trials.Registry) -> tuple[str, str, str]:
    """Comprueba que la congelada `path` es una huérfana y devuelve su commit, su run y su nombre.

    Una huérfana: ningún evento `freeze` con su id en el registro, y en HEAD tal como la
    commiteó `freeze`. Es decir, la añadió un commit con un solo padre, el que ella apunta
    (`commit`), que solo añade su .json y sus sellos, y que ningún commit posterior toca
    (`timestamp.freeze_commit`, lo mismo que mira `timestamp.require`). Cualquier otra cosa es
    ambigua, y revertir podría deshacer lo que no es suyo.

    :returns: el commit que la añadió, el run que congela y su nombre.
    :raises SystemExit: si no lo es o no se sabe, con por qué; nada revertido.
    """
    frozen_id, rel = path.stem, str(path.relative_to(repo))
    nothing = "nothing reverted"
    if not trials.ID.fullmatch(frozen_id):
        # `freeze` siempre escribe `<id>.json` (revisor de Fn-1, m-4).
        raise SystemExit(f"{timestamp.orphan(path)}; {nothing}")
    if timestamp.id_freezes(frozen_id, log):
        if not timestamp.freeze_events(path, log):
            raise SystemExit(f"{timestamp.not_frozen(path, log)}; it is not an orphan, {nothing}")
        raise SystemExit(
            f"the registry has the freeze of {frozen_id}: it is not an orphan, {nothing}"
        )
    try:
        frozen = json.loads(path.read_text())
        run_id, parent, name = frozen["run_id"], frozen["commit"], frozen["name"]
    except (json.JSONDecodeError, KeyError, TypeError, OSError) as exc:
        raise SystemExit(
            f"{rel} cannot be read ({type(exc).__name__}), so its run is unknown: {nothing}"
        ) from exc
    if not all(isinstance(v, str) for v in (run_id, parent, name)) or not NAME.fullmatch(name):
        raise SystemExit(f"{rel} does not say its run_id, commit and name: {nothing}")
    added = git_bytes(repo, "log", "-1", "--format=%H", "--diff-filter=A", "HEAD", "--", rel)
    commit = (added or b"").decode().strip()
    if not commit or git_bytes(repo, "cat-file", "-e", f"HEAD:{rel}") is None:
        raise SystemExit(f"HEAD does not contain the commit that added {rel}: {nothing}")
    added_by = f"the commit that added {rel}"
    if problem := timestamp.freeze_commit(path, repo, commit, parent, added_by):
        raise SystemExit(f"{problem}: {nothing}")
    return commit, run_id, name


def commit_files(repo: Path, files: dict[Path, bytes], message: str, parent: str) -> None:
    """Escribe `files` (en `repo`) y los commitea juntos sobre `parent`, o no deja ninguno.

    Sobre `parent`, el commit que apunta la congelada: si HEAD ya no es ese (otro commit mientras
    se sellaba), se niega antes de escribir nada, porque la incubación nunca aceptaría un commit
    de `freeze` sobre otro (`timestamp.freeze_commit`; revisor del paso 1, M-1).

    Lo que ya está en un commit nunca se borra: un Ctrl-C justo al acabar `git commit` llega con
    el commit hecho (Mejora Continua, run 35), y borrar entonces dejaría el árbol sin la congelada
    que git sí tiene. Solo se quitan si HEAD sigue donde estaba, y si no se puede saber, tampoco
    (`left_added` dice entonces qué queda y qué hacer).

    :raises SystemExit: si HEAD no es `parent` o falla git.
    """
    rels = [str(p.relative_to(repo)) for p in files]
    head = git("rev-parse", "HEAD", repo=repo)
    if head != parent:
        raise SystemExit(
            f"HEAD moved while stamping ({parent[:12]} to {head[:12]}), nothing frozen: freeze "
            "again"
        )
    try:
        for p, content in files.items():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)
        git("add", "--", *rels, repo=repo)
        git("commit", "-q", "-m", message, "--", *rels, repo=repo)
    except BaseException as exc:
        # Sin commit, los archivos no se quedan: el siguiente intento diría que el árbol tiene
        # cambios.
        now = current_head(repo)
        if now == head:
            with contextlib.suppress(subprocess.CalledProcessError):
                git("reset", "-q", "--", *rels, repo=repo)
            for p in files:
                p.unlink(missing_ok=True)
        if isinstance(exc, subprocess.CalledProcessError):
            if now == head:
                raise SystemExit(f"git {exc.cmd[1]} failed, nothing frozen: {exc.stderr}") from exc
            raise SystemExit(left_added(repo, rels, now, exc)) from exc
        raise


def current_head(repo: Path) -> str | None:
    """Devuelve el HEAD de `repo`, o None si no se puede leer."""
    try:
        return git("rev-parse", "HEAD", repo=repo)
    except (OSError, subprocess.CalledProcessError):
        return None


def left_added(
    repo: Path, rels: list[str], head: str | None, exc: subprocess.CalledProcessError
) -> str:
    """Dice qué deja escrito y añadido un `git` fallido de `commit_files`, por qué y qué hacer.

    Pasa si HEAD se movió entre medias (otro commit, de otro proceso, o el suyo si git falló tras
    hacerlo) o si no se pudo leer: los archivos no se borran, porque podrían estar ya en un
    commit. Si HEAD los tiene tal como se escribieron, el commit es casi seguro el suyo, aunque
    también podría ser el de otro proceso que commiteó el índice con ellos dentro.

    :param head: HEAD tras el fallo (`current_head`), o None si no se pudo leer.
    """
    files = " ".join(rels)
    failed = f"git {exc.cmd[1]} failed ({(exc.stderr or '').strip() or exc.returncode})"
    if head is not None and in_head(repo, rels):
        frozen_id = next(Path(r).stem for r in rels if r.endswith(".json"))
        return (
            f"{failed}, but HEAD moved meanwhile and already has {files} as written: it is "
            f"probably this freeze, committed without its freeze event in the registry. Run "
            f"`{timestamp.RECOVER} {frozen_id}`: it checks that the commit is this freeze alone, "
            "reverts it and freezes again"
        )
    why = "HEAD could not be read afterwards" if head is None else "HEAD moved meanwhile"
    return (
        f"{failed}, and {why}, so {files} were left written and added (deleting them could lose "
        "a commit). Look at `git log`: if the last commit is not this freeze, run "
        f"`git rm --cached -- {files}` and delete them"
    )


def in_head(repo: Path, rels: list[str]) -> bool:
    """Dice si el HEAD de `repo` tiene `rels` tal como están en el árbol."""
    try:
        git("diff", "--quiet", "HEAD", "--", *rels, repo=repo)
    except (OSError, subprocess.CalledProcessError):
        return False
    return True


def name_taken(
    name: str, repo: Path, run_id: str, log: trials.Registry, skip: str | None = None
) -> str | None:
    """Dice si el nombre ya lo tiene una congelada de `repo`, cuál y de qué run es.

    El id no se repite nunca, y el nombre tampoco entre las congeladas que hay: dos con el mismo
    se confundirían en el panel. Solo vuelve a salir cuando
    `recover` congela otra vez la huérfana que acaba de revertir. Si es el mismo run, que ya está
    congelado: con otro nombre `freeze` se negaría igual (`once`), y sin decirlo haría falta un
    segundo intento para saberlo; salvo que los huecos dejaran su incubación sin veredicto
    (Inc-10), y entonces el reintento lleva otro nombre. Si no la escribió `freeze`, lo que dice
    `timestamp.not_frozen`:
    una huérfana se recupera con `recover`, y un retoque se deshace desde git.

    :param skip: el id de una congelada que no cuenta, la huérfana que `recover` va a revertir.
    :returns: el motivo para negarse, o None si nadie lo tiene.
    """
    for path, frozen in frozen_files(repo):
        if frozen is None or frozen.get("name") != name or path.stem == skip:
            continue
        if not timestamp.freeze_events(path, log):
            return timestamp.not_frozen(path, log)
        rel, frozen_run = path.relative_to(repo), frozen.get("run_id")
        if frozen_run == run_id:
            return (
                f"{run_id} is already frozen as {name} ({rel}): a trial is frozen only once, or "
                "again under another name if gaps left its incubation with no verdict (void)"
            )
        of = f", which freezes {frozen_run}" if frozen_run else ""
        return f"{rel} is already called {name}{of}: choose another name"
    return None


def id_taken(path: Path, repo: Path, log: trials.Registry) -> str | None:
    """Dice si el id de la congelada `path` ya existe, como archivo (o sello) o como evento.

    No debería pasar nunca (`trials.new_id` lleva la hora y un sufijo al azar), pero se comprueba:
    dos congeladas con el mismo id serían una sola para `require` y para `recover`.

    :returns: el motivo para negarse, o None si es nuevo.
    """
    own = [path, *(timestamp.stamp_path(path, t) for t in timestamp.TSAS)]
    found = [str(p.relative_to(repo)) for p in own if p.exists()]
    if timestamp.id_freezes(path.stem, log):
        found.append("a freeze event in the registry")
    if not found:
        return None
    return (
        f"the new id {path.stem} already exists ({', '.join(found)}), so nothing frozen: freeze "
        "again, which gives another id"
    )


def check_name(name: str) -> None:
    """Comprueba que `name` vale como nombre de congelada: un nombre de archivo, nunca una ruta.

    Ni con forma de id (`trials.ID`): `--recover` los distingue por ella.

    :raises SystemExit: si no.
    """
    if not NAME.fullmatch(name):
        raise SystemExit(f"{name!r}: a name is lowercase letters, digits, '.', '_' and '-'")
    if trials.ID.fullmatch(name):
        raise SystemExit(
            f"{name!r} looks like an id (YYYYMMDD-HHMMSS-...): a name cannot, so that "
            "`--recover` tells them apart"
        )


def check_where(repo: Path, registry: Path | None) -> Path:
    """Comprueba que se congela en la rama `main` del worktree principal, con el registro común.

    En la rama de un carril, el commit desaparecería al rebasarla sobre main antes de fusionar, y
    con ella la prueba de cuándo se congeló. Y un registro que no es el común (CAYIFORGE_TRIALS)
    puede no tener todas las pruebas de la familia.

    :returns: el directorio del registro con que se juzga.
    :raises SystemExit: si no.
    """
    main = check_main(repo)
    common = main / "trials"
    if registry is None and trials.location(repo) != common:
        # Por qué: CAYIFORGE_TRIALS, o un GIT_DIR heredado (un hook), con el que `trials.location`
        # mira el worktree de otro repo (revisor-b del paso 0, m-6).
        why = [trials.ENV] if os.environ.get(trials.ENV) else []
        if git_dir := os.environ.get("GIT_DIR"):
            why.append(f"GIT_DIR={git_dir} is set, so git looks at that repo: unset it")
        raise SystemExit(
            f"the registry is {trials.location(repo)} ({'; '.join(why) or trials.ENV}): freeze "
            f"only judges with the common one, {common}"
        )
    return registry or common


def check_main(repo: Path) -> Path:
    """Comprueba que `repo` es el worktree principal y está en la rama `main`.

    :returns: el worktree principal.
    :raises SystemExit: si no.
    """
    main = main_worktree(repo)
    if main.resolve() != repo.resolve():
        raise SystemExit(f"freeze only in the main worktree ({main}), not in {repo}")
    branch = git("rev-parse", "--abbrev-ref", "HEAD", repo=repo)
    if branch != "main":
        raise SystemExit(f"freeze only on the main branch, not on {branch!r}")
    return main


@dataclass(frozen=True)
class Check:
    """Una comprobación de `freeze`: si pasa y qué dice (si no pasa, el motivo y qué hacer)."""

    code: str
    passed: bool
    text: str


def check(code: str, ok_text: str, failure: str | None) -> Check:
    """Construye una comprobación, que pasa si no hay motivo para negarse (`failure`)."""
    return Check(code, failure is None, failure or ok_text)


def refuse(checks: list[Check]) -> None:
    """Se niega con el motivo de la primera comprobación que no pasa.

    :raises SystemExit: si alguna no pasa.
    """
    failed = next((c for c in checks if not c.passed), None)
    if failed is not None:
        raise SystemExit(failed.text)


def registry_checks(repo: Path, registry: trials.Registry, root: Path) -> list[Check]:
    """Comprueba que el registro está íntegro: su cadena, su última foto y cada congelada de git.

    La cadena destapa una línea borrada en medio, pero no que falte la cola: un registro truncado,
    borrado (`git clean -X`) o restaurado de una copia vieja bajaría M sin aviso. La foto de la
    rama `registro` y cada archivo congelado guardan lo que había: si el registro ya no lo tiene,
    le faltan pruebas. De lo apuntado después, se ve que falte una prueba con resultado: sus
    rentabilidades quedan sin lanzamiento (`trials.orphan_returns`). Y que estén las
    rentabilidades que lee el juicio (`trials.missing_returns`; Dk-3).

    :param root: el directorio del registro, para los mensajes.
    """
    problems = "; ".join(registry.problems)
    return [
        check(
            "chain",
            "Registry chain intact",
            f"the registry {root} is not intact ({problems}): a trial may be missing, so the bar "
            "cannot be trusted"
            if problems
            else None,
        ),
        check("snapshot", "The registry grew from its last snapshot", not_grown(repo, root)),
        check(
            "tail", "The registry reaches every frozen config", not_reached(repo, registry, root)
        ),
        check(
            "returns", "Every saved returns has its launch", trials.orphan_returns(registry, root)
        ),
        check(
            "returns_kept",
            "The returns of every trial and demo result are kept",
            trials.missing_returns(registry, root),
        ),
    ]


def not_grown(repo: Path, root: Path) -> str | None:
    """Busca una foto de la que el registro de `root` no sale solo añadiendo, o que no haya foto.

    Que `trials.jsonl` empiece, byte a byte, por el de cada foto: lo mismo que mira
    scripts/snapshot-registry.sh antes de hacer la siguiente. Antes de la primera congelada es la
    única ancla del registro, así que sin ninguna foto no se congela. La comparación está también
    en el script, en bash, a propósito: es una sola línea, el script tiene que funcionar sin el
    entorno de Python, y llamarlo desde aquí lanzaría bash en cada vista del panel.

    :param repo: el checkout, en cuyo git están las fotos.
    :param root: el directorio del registro.
    :returns: el motivo para negarse, o None si sale de todas.
    """
    log = root / trials.LOG
    now = log.read_bytes() if log.exists() else b""  # solo crece: leerlo sin candado vale
    found = [ref for ref in SNAPSHOTS if git_bytes(repo, "rev-parse", "-q", "--verify", ref)]
    if not found:
        return (
            f"there is no snapshot of the registry (the registro branch) in {repo}: until the "
            "first freeze it is the only anchor of the registry. Take one with "
            "scripts/snapshot-registry.sh, push it, and freeze again"
        )
    for ref in found:
        before = git_bytes(repo, "cat-file", "blob", f"{ref}:{SNAPSHOT_LOG}")
        if before is None:
            return f"the snapshot {ref} has no {SNAPSHOT_LOG}: it was not made by the script"
        if not now.startswith(before):
            return (
                f"the registry {root} does not start with its snapshot {ref}: it was truncated, "
                "edited or restored from an older copy, so trials may be missing. Restore it "
                'whole (docs/backtest.md, "Su copia")'
            )
    return None


def git(*args: str, repo: Path) -> str:
    """Ejecuta git en `repo` sin las variables GIT_* heredadas (`trials.own_git`): su salida.

    Con un GIT_DIR o un GIT_INDEX_FILE heredados (git se los exporta a un hook, y a todo lo que
    el hook lance), `freeze` y `recover` mirarían, commitearían o revertirían en otro repo, y un
    GIT_AUTHOR_DATE heredado fecharía mal el commit (revisor del paso 0, m-4). La identidad y la
    firma salen de la config de git, que sí pasa.

    :raises subprocess.CalledProcessError: si git falla.
    """
    return trials.own_git(repo, *args)


def git_bytes(repo: Path, *args: str) -> bytes | None:
    """Ejecuta git en `repo`, sin lo heredado (`git`): su salida tal cual, o None si falla."""
    return trials.git_bytes(repo, *args)


def main_worktree(repo: Path) -> Path:
    """Devuelve el worktree principal del repo de `repo`, sin lo heredado (`git`).

    Como `store.main_worktree`, que está en el hash del simulador: sin git, `repo`.
    """
    listing = git_bytes(repo, "worktree", "list", "--porcelain")
    if not listing:
        return repo
    # La primera entrada es siempre el worktree principal.
    return Path(listing.decode().splitlines()[0].removeprefix("worktree "))


@dataclass(frozen=True)
class Frozen:
    """Una congelada de git: su id, el de su archivo (su identidad), y su nombre."""

    id: str
    name: str


def frozen_files(repo: Path) -> list[tuple[Path, dict | None]]:
    """Lee las congeladas de `repo`, en orden: cada .json con lo que dice, o None si no se lee."""
    out: list[tuple[Path, dict | None]] = []
    for path in sorted((repo / FROZEN).glob("*.json")):
        try:
            frozen = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            frozen = None
        out.append((path, frozen if isinstance(frozen, dict) else None))
    return out


def frozen_trials(repo: Path, skip: Collection[str] = ()) -> dict[str, Frozen]:
    """Lee las pruebas congeladas en `repo`: el id y el nombre de cada una, por su `trial_key`.

    Las que no se leen o no tienen `trial_key` quedan fuera: con una así, `registry_checks` ya se
    niega (`not_reached`). Con varias de la misma prueba (una sin veredicto por huecos y su
    reintento), la última.

    :param skip: los ids de las que no cuentan: la huérfana que `recover` va a revertir y los
        intentos sin veredicto por huecos, que siguen en el árbol sin impedir congelar otra vez.
    """
    out = {}
    for path, frozen in frozen_files(repo):
        if path.stem in skip:
            continue
        if frozen is not None and isinstance(key := frozen.get("trial_key"), str):
            out[key] = Frozen(path.stem, str(frozen.get("name", path.stem)))
    return out


def not_reached(repo: Path, registry: trials.Registry, root: Path) -> str | None:
    """Busca una congelada de git cuya cabeza del registro ya no está en él, o que no se lee.

    O sin `trial_key`: sin ella, `frozen_trials` no la ve y la misma prueba se podría congelar otra
    vez.

    :param root: el directorio del registro, para el mensaje.
    :returns: el motivo para negarse, o None si el registro llega a todas.
    """
    known = set(registry.hashes)
    for path in sorted((repo / FROZEN).glob("*.json")):
        rel = path.relative_to(repo)
        try:
            frozen = json.loads(path.read_text())
            head = frozen.get("registry_head")
        except (json.JSONDecodeError, AttributeError) as exc:
            # Sin su cabeza no se sabe si al registro le falta la cola.
            return f"{rel} cannot be read ({type(exc).__name__}): fix it from git"
        if not isinstance(frozen.get("trial_key"), str):
            return f"{rel} has no trial_key, so its trial could be frozen again: fix it from git"
        if head and head not in known:
            return (
                f"the registry {root} does not reach {rel}, frozen with it: it was truncated, "
                "deleted or restored from an older copy, so trials may be missing. Restore it "
                "whole (docs/backtest.md, the registry)"
            )
    return None


def candidate(
    registry: trials.Registry, run_id: str, root: Path, judged: dict[str, judge.Family]
) -> tuple[judge.Trial, judge.Family]:
    """Busca la prueba de `run_id` en el juicio de su familia.

    :param root: el directorio del registro, para los mensajes.
    :param judged: el juicio de cada familia del registro (judge.families).

    :raises SystemExit: si el run no está, es un papel, no dio resultado (`error` o `aborted`) o
        no es el último de su prueba.
    """
    result = next(
        (e for e in registry.events if e["event"] == "result" and e["run_id"] == run_id), None
    )
    if result is None:
        if any(e["event"] == "launch" and e["run_id"] == run_id and "paper" in e
               for e in registry.events):  # fmt: skip
            raise SystemExit(f"{run_id} is a paper: a paper is never frozen")
        raise SystemExit(f"{run_id} is not in the registry {root}")
    if result["status"] not in trials.COUNTED:
        raise SystemExit(f"{run_id} ended {result['status']}: only an ok run can be frozen")
    launch = next(
        (e for e in registry.events if e["event"] == "launch" and e["run_id"] == run_id), None
    )
    if launch is None:
        raise SystemExit(f"{run_id} has no launch in the registry")
    family = judged[launch["family"]]
    trial = next(t for t in family.trials if t.key == result["trial_key"])
    if trial.result["run_id"] != run_id:
        raise SystemExit(
            f"{trial.result['run_id']} is a later result of the same trial: freeze that one"
        )
    return trial, family


def trial_checks(
    trial: judge.Trial,
    family: judge.Family,
    judged: dict[str, judge.Family],
    catalog: Path,
    simulator: str,
    frozen: dict[str, Frozen],
    strategy: "Strategy | None" = None,
    assumed: dict[str, list[str]] | None = None,
    *,
    demos: "Demos",
    off_catalog: dict[str, tuple[str, str | None]] | None = None,
    cheaper: "CheaperRules | None" = None,
) -> list[Check]:
    """Comprueba todo lo que hace falta para congelar una prueba, sin pararse en la primera.

    Que su familia no es de demostración (`trials.DEMO_FAMILIES`, Cayi, 2026-11-23): sus
    parámetros se eligieron mirando los datos para enseñar algo, así que su DSR no dice nada. Que
    acabó `ok` y se lanzó desde su TOML (el config.json de un run trae los parámetros
    resueltos, y un grid se incubaría con su rango viejo). Que no está ya congelada:
    dos congeladas serían dos incubaciones del mismo experimento, y la segunda podría
    elegir a posteriori cuándo empieza la suya; lo que pasó con sus intentos anteriores lo mira
    `incubated`, aparte. Que ninguna familia de demostración la cuenta ni
    lanzó su misma config, y que ninguna otra tiene un listón más alto (`elsewhere`). Que la
    estrategia está en git en este
    checkout (si no, lo congelado apuntaría a un código que nadie más puede repetir). Que se
    simuló con el catálogo de verdad y con los supuestos por defecto: como no
    son parte de la prueba, repetirla con comisiones a 0 sustituiría a la pesimista; y que tampoco
    las demás pruebas de la familia, que fijan el listón, cuentan con un resultado de otro
    catálogo (`family_catalog`, Reg-1) ni con otros supuestos (`family_assumptions`, Au-9-c). Que
    se simuló con las reglas de Hyperliquid que rigen hoy (`candidate_rules`; Cayi, Cand-1 = a) y
    que ninguna otra prueba de la familia cuenta con unas más baratas o de ninguna fila de la tabla
    (`family_rules`, Fam-1 = b: con unas iguales o más duras de una fila sí cuentan). Que
    el simulador y la estrategia son los de su
    resultado. Que no dejó límites sin llenar, ni se le rechazaron órdenes por margen, ni se le
    cancelaron al llenarse, ni envió un stop al ver un fill de dentro de una vela, ni una posición
    acabó sin el stop que no se le aceptó, ni su estrategia se paró por un problema
    (`limits_skipped`, `margin_rejected`, `margin_canceled`, `stops_on_fills`,
    `positions_without_stop`, `stopped`). Que su familia tiene al menos dos pruebas con Sharpe:
    con una, la varianza entre pruebas es 0 y el DSR no se deflacta. Y su DSR con
    la M de congelar (`dsr_with_pending`).

    :param catalog: el de los datos de verdad. Uno de prueba no es un supuesto ni entra en la
        `trial_key`: su resultado sustituiría al de los datos de verdad. Se compara la ruta
        resuelta, no el texto de la config: `data/catalog` es relativo al directorio de trabajo.
    :param simulator: el hash del simulador de ahora (`trials.simulator_sha256`).
    :param frozen: el id y el nombre de cada congelada, por su `trial_key` (`frozen_trials`),
        sin las que quedaron sin veredicto por huecos (Inc-10).
    :param strategy: su estrategia ahora (`strategy_now`), si ya se miró; si no, se mira.
    :param assumed: los supuestos de cada prueba de la familia (`family_changes`), si ya se
        miraron; si no, se miran. La vista de pruebas los mira una vez por familia: por fila, el
        coste crecería con el cuadrado de las pruebas.
    :param demos: lo lanzado en las familias de demostración (`demo_launches` sobre el
        registro): todos los lanzamientos y resultados, también los que no cuentan, que `judged`
        no trae. Obligatorio (revisor-b del paso del registro, m-4): sacado
        de `judged` cuando faltaba, comprobaba menos sin decirlo.
    :param off_catalog: las pruebas de la familia sobre otro catálogo (`off_catalog_trials`), si
        ya se miraron; si no, se miran. Como `assumed`, la vista lo mira una vez por familia.
    :param cheaper: las reglas de Hyperliquid de hoy y las pruebas de la familia que cuentan con
        unas más baratas o de ninguna fila (`cheaper_rules`), si ya se miraron; si no, se miran.
        Como `assumed`.
    :returns: las comprobaciones en el orden en que `freeze` se niega.
    """
    r = trial.result
    run_id = r["run_id"]
    path = trial.launch["config"]["strategy"]["path"]
    strategy = strategy or strategy_now(path)
    source = trial.launch.get("source") or ""
    used, expected = trial.launch.get("catalog_path"), str(catalog.resolve())
    assumed = family_changes(family) if assumed is None else assumed
    changes = assumed[trial.key]
    cheaper = cheaper_rules(family) if cheaper is None else cheaper
    with_sharpe = sum(t.result["sr"] is not None for t in family.trials)
    dsr = dsr_with_pending(trial, family)
    in_progress = family.m_with_pending - family.m
    m = f"M = {family.m_with_pending}"
    # Pap-2 = b: los papeles cuentan en M; que se vea de dónde sale.
    parts = [
        f"{len(family.trials)} trials",
        *([f"{len(family.papers)} papers"] if family.papers else []),
        *([f"{in_progress} in progress"] if in_progress else []),
    ]
    again = same_trial(trial)
    return [
        check(
            "demo",
            "Not a demo family",
            f"family {family.name} is a demonstration family: its parameters were chosen by "
            "looking at the data, to show something in the panel, so it is never frozen"
            if family.name in trials.DEMO_FAMILIES
            else None,
        ),
        check(
            "status",
            "Ended ok",
            None
            if r["status"] == "ok"
            else f"{run_id} ended {r['status']}: only an ok run can be frozen",
        ),
        check(
            "source",
            "Launched from its TOML",
            f"{run_id} was repeated from {source}, with the parameters already resolved (a grid "
            f"would be incubated with its old range): run it again from its TOML and freeze that "
            f"run. {again}"
            if source.endswith(".json")
            else None,
        ),
        check(
            "once",
            "Not frozen yet",
            f"this trial is already frozen as {frozen[trial.key].name} ({FROZEN}/"
            f"{frozen[trial.key].id}.json): a trial is frozen only once"
            if trial.key in frozen
            else None,
        ),
        check(
            "family",
            "No demo family tried it, nor another with a higher M",
            elsewhere(judged, trial, family, demos),
        ),
        check("failures", "No failed simulation left unrepeated", unrepeated(family)),
        check("git", "Strategy code in git in this checkout", strategy.not_in_git),
        check(
            "catalog",
            "Simulated on the real catalog",
            None
            if used == expected
            else f"{run_id} was simulated on the catalog {used!r}, not on {expected!r}: run it "
            f"again on that one and freeze that run. {same_trial(trial, ANOTHER_CATALOG)}",
        ),
        check(
            "family_catalog",
            "The family's bar comes from the real catalog",
            family_catalog(trial, family, expected, off_catalog),
        ),
        check(
            "assumptions",
            "Default simulator assumptions",
            f"{run_id} was simulated with other assumptions than the defaults: "
            f"{'; '.join(changes)}. Run it again with the defaults and freeze that run. "
            f"{same_trial(trial, BLOCKS_THE_FAMILY)}"
            if changes
            else None,
        ),
        check(
            "family_assumptions",
            "The family's bar comes from default assumptions",
            family_assumptions(trial, family, assumed),
        ),
        check(
            "rules",
            "Simulated with today's Hyperliquid rules",
            candidate_rules(trial, cheaper),
        ),
        check(
            "family_rules",
            "The family's bar comes from rules as hard as today's",
            family_rules(trial, family, cheaper),
        ),
        check(
            "simulator",
            "Computed with the current simulator",
            None
            if r["simulator_sha256"] == simulator
            else f"{run_id} was computed with another simulator: run it again and freeze the "
            f"new run. {again}",
        ),
        check("limits", "No crossed limit left unfilled", limits_skipped(r, again)),
        check("margin", "No order rejected for margin", margin_rejected(r, again)),
        check("margin_canceled", "No order canceled for margin", margin_canceled(r, again)),
        check(
            "stops_on_fills",
            "No stop sent on a fill inside a candle",
            stops_on_fills(r, again),
        ),
        check(
            "unprotected",
            "No position without the stop it was sent",
            positions_without_stop(r, again),
        ),
        check("stopped", "Strategy not stopped by a problem", stopped(r, again)),
        check(
            "strategy",
            "Computed with the current strategy code",
            None
            if r["strategy_sha256"] == strategy.sha256
            else f"the strategy code changed since {run_id}: it is another trial",
        ),
        check(
            "sharpes",
            f"{with_sharpe} trials with a Sharpe (2 needed)",
            None
            if with_sharpe >= 2
            else f"only {with_sharpe} trials of family {family.name} with a Sharpe: the variance "
            "across trials needs at least 2, and without it the DSR is not deflated",
        ),
        check(
            "dsr",
            f"DSR {judge.dsr_text(dsr)} with {m} at freeze ≥ {selection.DSR_THRESHOLD}",
            None
            if dsr is not None and dsr >= selection.DSR_THRESHOLD
            else f"DSR {judge.dsr_text(dsr)} with {m}"
            f"{f' ({" + ".join(parts)})' if len(parts) > 1 else ''}: below the "
            f"{selection.DSR_THRESHOLD} bar to incubate",
        ),
    ]


def incubated(earlier: attempts.History, at: pd.Timestamp) -> Check:
    """Comprueba que la prueba no vio ya su incubación: sus intentos anteriores (Inc-10 = a').

    Una prueba se congela otra vez solo si cada intento anterior no llegó a arrancar o los
    huecos lo dejaron sin veredicto (`attempts`); si no, la segunda incubación sería otra tirada
    del mismo experimento. Va aparte de `trial_checks`, detrás: necesita la cadena de la
    incubación y git, y el panel la mira una vez por vista.

    Y no antes de que acabe la ventana de un intento sin veredicto (`attempts.History.unfinished`):
    `incubate` solo escribe un `void` acabada la ventana, así que uno anterior lo apuntó alguien a
    mano a mitad de su incubación (revisor de Inc-10, M-1).

    :param earlier: los intentos anteriores de la prueba (`attempts.history`).
    :param at: la hora de congelar: ahora (`freeze` la toma después, y solo puede ser más tarde).
    """
    refusal = earlier.refusal or earlier.unfinished(at)
    return Check("incubated", refusal is None, refusal or attempts.passed(earlier))


def unrepeated(family: judge.Family) -> str | None:
    """Dice por qué no se congela una familia con fallos de simulación sin repetir.

    Un run que falla al simular (no al preparar la config o los datos) no da resultado ni cuenta
    en M: si era de los peores, el listón saldría más bajo. Se desbloquea arreglando la causa (el
    simulador o la estrategia) y relanzando esa config en su familia (`trials.unrepeated_failures`).

    :returns: el motivo para negarse, o None si no queda ninguno.
    """
    if not family.unrepeated:
        return None
    first, more = family.unrepeated[0], len(family.unrepeated) - 1
    others = f" and {more} more" if more else ""
    return (
        f"{first}{others} of family {family.name} failed after preparing its data and was not "
        "run again with a result: a failed run does not count in M, so the bar could be too "
        "low. To unblock it, fix the cause (simulator or strategy) and launch the same config "
        "again in this family (its launch in the registry), on the catalog of the failure or "
        "on the real one: a result on the same days clears it, with whatever strategy code. The "
        "days are those it actually ran (the window in its "
        "result line of the registry), not the requested start and end, which are not compared: "
        "if the catalog has grown since, set start and end to that window. A failure recorded "
        "without its window clears with the same trial (the same strategy code, parameters, "
        "account and days), or with the config exactly as requested if it requests both start "
        "and end; one recorded without its phase also clears if that config fails again while "
        "preparing with the same error"
    )


# Qué pasa, además de subir N, si la repetición de una prueba con otros supuestos sale otra prueba:
# la vieja sigue contando con los suyos (`family_assumptions`).
BLOCKS_THE_FAMILY = (
    "this result still counts, with its other assumptions, so its family stays unable to freeze"
)


# Lo mismo con un resultado sobre un catálogo que no es el de verdad (`family_catalog`).
ANOTHER_CATALOG = (
    "this result still counts, on its other catalog, so its family stays unable to freeze"
)


def same_trial(trial: judge.Trial, otherwise: str = "this result still counts") -> str:
    """Dice cuándo repetir el run de una prueba da la misma prueba, y qué pasa si no.

    Repetir sustituye al resultado sin sumar a M solo si la `trial_key` sale igual: los mismos
    días, el mismo código de la estrategia, los mismos parámetros resueltos y la misma cuenta. El
    catálogo, los supuestos y el simulador no entran en ella; pero `strategies/` sí entra en el
    hash del simulador, así que "otro simulador" puede ser también otra estrategia, y entonces es
    otra prueba. Si sale otra, M sube, y la vieja sigue contando: nada se anula.

    :param otherwise: qué pasa, además de subir N, si sale otra prueba.
    """
    return (
        "It is the same trial, and adds nothing to N, only with the same trial_key: the same "
        f"days ({same_days(trial)}), strategy code, resolved parameters and account. Otherwise "
        f"it is a new trial: N goes up and {otherwise}"
    )


def same_days(trial: judge.Trial) -> str:
    """Dice qué `start` y `end` pedir para que repetir una prueba corra los mismos días.

    El `end`, donde acabó (`window`, que cada resultado apunta desde Err-w1): con el rango abierto,
    un catálogo que ha crecido correría más días. El `start`, el pedido si lo había, y no la
    primera barra: en un grid, de él salen los días previos que fijan su rango, y moverlo cambiaría
    sus parámetros resueltos. En un resultado sin `window`, los días están en el config.json del
    run.

    Un run lanzado desde el config.json de otro no sabe qué `start` se pidió: el suyo es ya la
    primera barra de aquel. Se le manda al de su TOML y, solo si no pone ninguno, a ese.
    """
    asked = trial.launch["config"]["data"].get("start")
    window = trial.result.get("window") or {}
    saved = "(runs/<run_id>/config.json)"
    began = f"start = {window['start']!r}" if window else f"start where it began {saved}"
    if (trial.launch.get("source") or "").endswith(".json"):
        resolved = f"start = {asked!r}" if asked else began
        start = f"the start that its TOML requests, or {resolved} if it sets none"
    elif asked:
        start = f"start = {asked!r}, as requested"
    else:
        start = began
    end = f"end = {window['end']!r}, where it ended" if window else f"end where it ended {saved}"
    return f"{start}, and {end}"


def others_wording(more: int) -> tuple[str, str, str, str]:
    """Elige las palabras de un mensaje sobre otras pruebas de la familia, sean una o varias.

    :param more: cuántas hay además de la primera, que es la que el mensaje nombra.
    :returns: cuántas más (", and 2 more trials", o nada), "it" o "them", "trial" o "trials" y
        el principio de "es la misma prueba y no suma nada a N".
    """
    if not more:
        return "", "it", "trial", "is it the same trial, and adds"
    rest = f", and {more} more {'trial' if more == 1 else 'trials'}"
    return rest, "them", "trials", "are they the same trials, and add"


def family_changes(family: judge.Family) -> dict[str, list[str]]:
    """Dice qué supuestos no son los de por defecto en cada prueba de la familia, por `trial_key`.

    De la config del lanzamiento de su resultado que cuenta (`trials.assumption_changes`). Sus
    reglas de Hyperliquid se miran aparte (`cheaper_rules`).
    """
    return {t.key: trials.assumption_changes(t.launch["config"]) for t in family.trials}


def family_assumptions(
    trial: judge.Trial, family: judge.Family, assumed: dict[str, list[str]]
) -> str | None:
    """Dice por qué no se congela si otra prueba de la familia cuenta con otros supuestos (Au-9-c).

    El listón (la varianza entre pruebas) sale del resultado que cuenta de cada prueba, el que da
    `judge.families`: si alguno se simuló con otros supuestos que los de por defecto (comisiones a
    0, p. ej.), el listón no es el de la versión pesimista. Se mira la config de su lanzamiento,
    como en la comprobación `assumptions` de la propia prueba, que ya la cubre a ella. Una historia
    mixta cuyo resultado que cuenta es con los de por defecto solo lleva el aviso de la familia
    (`judge.family_warnings`). Cayi, 2026-11-24: "Au-9 c".

    Repetirlas solo es la misma prueba con la misma `trial_key` (`same_trial`): con el rango
    abierto y el catálogo crecido, o con otro código, es otra (sube M) y la vieja sigue contando,
    así que la familia sigue sin congelarse (revisor de Au-9-c, I-1; Cayi, R-1).

    :param assumed: los supuestos de cada prueba de la familia (`family_changes`).
    :returns: el motivo para negarse, con las pruebas y cómo salir, o None si no hay ninguna.
    """
    others = [
        (t.result["run_id"], assumed[t.key])
        for t in family.trials
        if t.key != trial.key and assumed[t.key]
    ]
    if not others:
        return None
    (first, changes), more = others[0], len(others) - 1
    rest, them, trials_, same = others_wording(more)
    return (
        f"the result that counts of {len(others)} other {trials_} of family {family.name} was "
        f"simulated with other assumptions than the defaults ({first}: {'; '.join(changes)})"
        f"{rest}, and the bar comes from {them}. Run {them} again with the defaults, on the same "
        "days (the start as requested and the end where each ended: the window in its result "
        "line of the registry or, in older ones, runs/<run_id>/config.json; dropping the venue "
        "section of that file gives the legacy assumptions, not the defaults) and with the same "
        f"strategy code: only then {same} nothing to N. Otherwise (an open end on a catalog that "
        "has grown, another strategy code, other resolved parameters) each is a new trial: N "
        "goes up and the old result still counts, so the family stays unable to freeze. Then "
        "freeze again"
    )


# Qué pasa, además de subir N, si la repetición de una prueba con reglas más baratas que las de
# hoy, o de ninguna fila de la tabla, sale otra prueba: la vieja sigue contando con las suyas
# (`family_rules`).
CHEAPER_RULES = (
    "this result still counts, with its cheaper rules, so its family stays unable to freeze"
)
UNLISTED_RULES = (
    "this result still counts, with its rules of no row of hl_rules.toml, so its family stays "
    "unable to freeze"
)
# Lo que se añade a en qué se apartan unas reglas que no son de ninguna fila (`cheaper_rules`).
UNLISTED = "no row of hl_rules.toml"


@dataclass(frozen=True)
class CheaperRules:
    """Las reglas de Hyperliquid de hoy y las pruebas de una familia que se repiten por ellas."""

    today: dict | None  # la fila en vigor (`hl_rules.current`); None si la tabla no se lee
    problem: str | None  # por qué no se lee, si no se lee
    # Por `trial_key`, en qué se apartan de las de hoy las de cada prueba cuyo resultado que
    # cuenta se simuló con unas más baratas o de ninguna fila de la tabla (`trials.told_rules`,
    # y `UNLISTED` al final), en el orden de la familia.
    trials: dict[str, list[str]]


def cheaper_rules(family: judge.Family, table: Sequence[dict] | None = None) -> CheaperRules:
    """Mira qué pruebas de la familia cuentan con reglas de Hyperliquid que obligan a repetirlas.

    Las de cada prueba, las de su resultado que cuenta (`trials.rules_of`), frente a la fila en
    vigor (`hl_rules.standing`; Cayi, Fam-1 = b): iguales o más duras, y de alguna fila de la
    tabla, cuenta; más baratas, que no se pueden comparar o de ninguna fila (un `[rules]` escrito
    a mano), hay que repetirla. Una vez por familia, como `family_changes`.

    :param table: las filas de la tabla (`hl_rules.rows`), si ya se leyeron; si no, se leen.
    """
    try:
        table = hl_rules.rows() if table is None else table
        today = hl_rules.current(table=table)
    except ValueError as exc:
        return CheaperRules(None, f"the Hyperliquid rules of today cannot be read: {exc}", {})
    found = {t.key: trials.rules_of(t.result, t.launch) for t in family.trials}
    said = {key: hl_rules.standing(rules, today, table) for key, rules in found.items()}
    return CheaperRules(
        today,
        None,
        {
            key: [
                *trials.told_rules(found[key], today),
                *([UNLISTED] if standing == hl_rules.UNLISTED else []),
            ]
            for key, standing in said.items()
            if standing in (hl_rules.CHEAPER, hl_rules.UNLISTED)
        },
    )


def candidate_rules(trial: judge.Trial, cheaper: CheaperRules) -> str | None:
    """Dice por qué no se congela una prueba simulada con otras reglas que las de Hyperliquid hoy.

    La candidata, siempre con las de hoy, también si las suyas eran más duras:
    lo que se sella y lo que juzga su incubación son las reglas que rigen de verdad. Repetirla es
    la misma prueba (las reglas no entran en la `trial_key`), así que no suma nada a M.

    :returns: el motivo para negarse, o None si son las de hoy.
    """
    if cheaper.today is None:
        return cheaper.problem
    run_id = trial.result["run_id"]
    found = trials.rules_of(trial.result, trial.launch)
    changes = trials.told_rules(found, cheaper.today)
    if not changes:
        return None
    otherwise = "this result still counts"
    if trial.key in cheaper.trials:
        otherwise = UNLISTED_RULES if UNLISTED in cheaper.trials[trial.key] else CHEAPER_RULES
    return (
        f"{run_id} was simulated with other Hyperliquid rules than today's: "
        f"{'; '.join(changes)}. Run it again with today's rules, from its TOML (without a "
        "[rules] section) and not from runs/<run_id>/config.json, which carries the rules it ran "
        f"with, and freeze that run. {same_trial(trial, otherwise)}"
    )


def family_rules(trial: judge.Trial, family: judge.Family, cheaper: CheaperRules) -> str | None:
    """Dice por qué no se congela si otra prueba de la familia cuenta con reglas más baratas.

    Fam-1 = b: cuando Hyperliquid cambia una regla oficial, las pruebas de la familia
    simuladas con reglas iguales o más duras que las de hoy siguen fijando el listón (con un
    aviso, `judge.bar_warnings`); las de reglas más baratas hay que repetirlas, o el listón
    saldría de cifras que hoy nadie puede conseguir. Y las de ninguna fila de la tabla (un
    `[rules]` escrito a mano), también si son más duras: Fam-1 no las cubre
    (`hl_rules.standing`). A la candidata la mira `candidate_rules`.

    Repetirlas solo es la misma prueba con la misma `trial_key` (`same_trial`), como en
    `family_assumptions`.

    :returns: el motivo para negarse, con las pruebas y cómo salir, o None si no hay ninguna.
    """
    if cheaper.today is None:
        return cheaper.problem
    by_key = {t.key: t.result["run_id"] for t in family.trials}
    others = [(by_key[k], said) for k, said in cheaper.trials.items() if k != trial.key]
    if not others:
        return None
    (first, changes), more = others[0], len(others) - 1
    rest, them, trials_, same = others_wording(more)
    return (
        f"the result that counts of {len(others)} other {trials_} of family {family.name} was "
        "simulated with Hyperliquid rules cheaper than today's or of no row of hl_rules.toml "
        f"({first}: {'; '.join(changes)})"
        f"{rest}, and the bar comes from {them}. Run {them} again with today's rules, from "
        "the TOML of each (without a [rules] section) and not from runs/<run_id>/config.json, "
        "which carries the rules each ran with; on the same days (the start as requested and the "
        "end where each ended: the window in its result line of the registry or, in older ones, "
        "that config.json) and with the "
        f"same strategy code: only then {same} nothing to N. Otherwise (an open end on a catalog "
        "that has grown, another strategy code, other resolved parameters) each is a new trial: "
        "N goes up and the old result still counts, so the family stays unable to freeze. Then "
        "freeze again"
    )


def off_catalog_trials(family: judge.Family, real: str) -> dict[str, tuple[str, str | None]]:
    """Da las pruebas de la familia cuyo resultado que cuenta no salió del catálogo de verdad.

    Por `trial_key`, en el orden de la familia, con su run y la ruta resuelta que apuntó su
    lanzamiento (`catalog_path`, que puede faltar). La vista de pruebas lo mira una vez por
    familia: mirarlo en cada fila haría crecer el coste con el cuadrado de las pruebas.

    :param real: la ruta resuelta del catálogo de verdad (`trials.real_catalog`).
    """
    return {
        t.key: (t.result["run_id"], t.launch.get("catalog_path"))
        for t in family.trials
        if t.launch.get("catalog_path") != real
    }


def family_catalog(
    trial: judge.Trial,
    family: judge.Family,
    real: str,
    off_catalog: dict[str, tuple[str, str | None]] | None = None,
) -> str | None:
    """Dice por qué no se congela si otra prueba de la familia cuenta sobre otro catálogo (Reg-1).

    El listón sale del resultado que cuenta de cada prueba de la familia, y el catálogo no entra
    en la `trial_key`: relanzar sobre un catálogo de juguete las pruebas que salieron mal
    sustituiría su resultado y movería el listón sin tocar a la candidata. El mismo criterio que
    la comprobación `catalog` de la candidata, que ya la cubre a ella: la ruta resuelta que apuntó
    su lanzamiento (`catalog_path`), y sin ella tampoco pasa. Cayi, 2026-11-27: "b".

    La salida tiene un matiz, y el mensaje lo dice: repetirlas sobre el de verdad solo las
    sustituye si sale la misma prueba (`same_trial`). Con otro código o, en un grid, con otro
    rango resuelto (sale de los días previos a `start`, que en otro catálogo pueden ser otros), es
    una prueba nueva: la de juguete cuenta para siempre y la familia no se congela.

    :param real: la ruta resuelta del catálogo de verdad (`trials.real_catalog`).
    :param off_catalog: las pruebas sobre otro catálogo (`off_catalog_trials`), si ya se
        miraron; si no, se miran. Con ellas, esto no recorre la familia.
    :returns: el motivo para negarse, con las pruebas y cómo salir, o None si no hay ninguna.
    """
    off = off_catalog_trials(family, real) if off_catalog is None else off_catalog
    count = len(off) - (trial.key in off)
    if not count:
        return None
    first, used = next(found for key, found in off.items() if key != trial.key)
    rest, them, trials_, same = others_wording(count - 1)
    return (
        f"the result that counts of {count} other {trials_} of family {family.name} was "
        f"simulated on another catalog than the real one ({first}: {used!r}){rest}, and the bar "
        f"comes from {them}. Run {them} again on {real!r}, on the same days (the start as "
        "requested and the end where each ended: the window in its result line of the registry "
        "or, in older ones, runs/<run_id>/config.json), with the same strategy code and, in a "
        f"grid, the same resolved range: only then {same} nothing to N. Otherwise (another "
        "strategy code, a grid whose range resolves differently on the real data, an open end on "
        "a catalog that has grown) each is a new trial: N goes up and the result on the other "
        "catalog counts for good, so the family stays unable to freeze. Then freeze again"
    )


def limits_skipped(result: dict, again: str) -> str | None:
    """Dice por qué no se congela un resultado con límites atravesadas sin llenar, o sin la cifra.

    El simulador llena toda límite que una barra atraviesa, como Hyperliquid (Cayi, Lim-1 = b,
    con el modelo de llenado del venue): `limits_skipped` es un vigía que debe dar siempre 0, y
    con alguna es un fallo del simulador, no de la estrategia. Sus cifras no son las del
    exchange. Un resultado de antes de la métrica tampoco (lo pesimista): no se sabe si las tuvo.

    :param again: cuándo repetirlo es la misma prueba (`same_trial`).
    :returns: el motivo para negarse, o None si no dejó ninguna.
    """
    run_id, skipped = result["run_id"], result.get("limits_skipped")
    if skipped is None:
        return (
            f"{run_id} does not say how many crossed limits it left unfilled (limits_skipped, "
            f"newer than the result): run it again. {again}"
        )
    if skipped:
        return (
            f"{run_id} left {skipped} crossed limit orders unfilled (limits_skipped): the "
            "simulator should fill every limit a bar crosses, as Hyperliquid does, so this is a "
            "fault of the simulator and its figures are not the exchange's. It cannot be frozen; "
            'report it (docs/backtest.md, "Órdenes límite y grid")'
        )
    return None


def margin_rejected(result: dict, again: str) -> str | None:
    """Dice por qué no se congela un run al que se le rechazaron órdenes por margen (M19-5).

    El simulador deniega la orden que Hyperliquid rechazaría por margen, y GridNeutral, Hold y
    SmaCross se paran al recibirla sin que el run falle: queda `ok`, con las cifras de una
    estrategia que dejó de operar. Cayi, 2026-11-25: no se congela, sea cual sea la estrategia.
    Se mira `orders_margin_rejected`, que apunta el simulador, y no el motivo de parada de cada
    estrategia. Un resultado de antes de apuntarla tampoco (lo pesimista).

    :param again: cuándo repetirlo es la misma prueba (`same_trial`).
    :returns: el motivo para negarse, o None si no se le rechazó ninguna.
    """
    run_id, rejected = result["run_id"], result.get("orders_margin_rejected")
    if rejected is None:
        return (
            f"{run_id} does not say whether orders were rejected for margin "
            f"(orders_margin_rejected, newer than the result): run it again. {again}"
        )
    if rejected:
        times = "once" if rejected == 1 else f"{rejected} times"
        return (
            f"{run_id} had orders rejected for insufficient margin {times} "
            "(orders_margin_rejected; GridNeutral, Hold and SmaCross stop when that happens): a "
            "run that ran out of margin cannot be frozen"
        )
    return None


def margin_canceled(result: dict, again: str) -> str | None:
    """Dice por qué no se congela un run con límites canceladas por margen al llenarse.

    El simulador llena lo que cabe de una límite que al ir a llenarse ya no cabe entera y cancela
    el resto, como Hyperliquid (`marginCanceled`), y el run sigue. Pero qué margen cuenta
    Hyperliquid en ese instante (si resta lo que reservan las demás órdenes) está sin medir: Cayi,
    19b-1 = a (2026-11-27), no se congela, igual que con los rechazos, hasta medirlo en testnet
    (docs/live.md). Un resultado de antes de apuntar la cifra tampoco (lo pesimista).

    :param again: cuándo repetirlo es la misma prueba (`same_trial`).
    :returns: el motivo para negarse, o None si no se le canceló ninguna.
    """
    run_id, canceled = result["run_id"], result.get("orders_margin_canceled")
    if canceled is None:
        return (
            f"{run_id} does not say whether limits were canceled for margin when they went to "
            f"fill (orders_margin_canceled, newer than the result): run it again. {again}"
        )
    if canceled:
        orders, they = ("limit order", "it") if canceled == 1 else ("limit orders", "they")
        return (
            f"{run_id} had {canceled} {orders} canceled for insufficient margin when {they} went "
            "to fill (orders_margin_canceled): the margin Hyperliquid counts at that moment is "
            "not measured yet, so it cannot be frozen until it is measured on testnet "
            "(docs/live.md)"
        )
    return None


def stops_on_fills(result: dict, again: str) -> str | None:
    """Dice por qué no se congela un run que envió stops al ver un fill de dentro de una vela.

    En vivo ese stop vigila desde el fill. En el simulador, el camino de la vela se eligió antes de
    que existiera: si abrió y cerró una posición dentro, la cobra entera aunque el precio pasara
    antes por el stop. Lo que eso mejora el run solo se puede estimar, y puede ser más
    (docs/backtest.md, "Stops y takes", "Lo que no cubre"): no se congela ninguno, ni en 1m, ni si
    el stop se rechazó o se canceló después. Cuentan todos menos los
    que se sabe que saldrían igual en vivo (`venue.is_late`; sesión principal, 2026-12-28): cuenta
    de más, y el mensaje dice por qué contó el primero y cómo enviarlo.

    Lee la línea del resultado en el registro (`trials.stops_sent`), que va en su cadena y en sus
    fotos, y no los archivos del run. Sin ninguna de las dos cifras no envió stops: hasta que se
    apuntan, un run que enviaba uno fallaba.

    :param again: cuándo repetirlo es la misma prueba (`same_trial`).
    :returns: el motivo para negarse, o None si no envió ninguno así.
    """
    run_id, answered = result["run_id"], result.get("stops_sent_on_fills")
    if answered is None:
        if not result.get("stops_sent"):
            return None
        return (
            f"{run_id} sent stops and does not say how many on a fill inside a candle "
            f"(stops_sent_on_fills): run it again. {again}"
        )
    if answered:
        first = result.get("first_stop_sent_on_fill")
        stops, them = ("1 stop", "the stop") if answered == 1 else (f"{answered} stops", "stops")
        return (
            f"{run_id} sent {stops} on seeing a fill inside a candle (stops_sent_on_fills): a "
            "candle does not say whether the price went through a stop before or after the other "
            "fills, so the run can come out better than it would have, by an amount that can only "
            f"be estimated. {f'The first one: {first}. ' if first else ''}While a position that a "
            "fill inside a candle opened, added to or reduced is alive, or until the close of the "
            "next candle after any other fill inside one, every stop counts, even if it has "
            "nothing to do with that fill, unless it is sent from the on_bar of an external bar: "
            "not from an order or position event or the on_bar of a bar that Nautilus builds "
            "itself; and from a clock alert or timer, or in answer to what one did, it counts "
            "after any fill inside a candle, however long ago. It cannot be frozen, and it still "
            f"counts in M. Send {them} at the close of the bar instead, from the on_bar of an "
            "external bar: with a market entry, right after it in the same on_bar call; with a "
            "resting limit, from the on_bar of the strategy bar or, to be sooner, of the external "
            "1m bars, subscribing to them too (another strategy code, so a new trial)"
        )
    return None


def positions_without_stop(result: dict, again: str) -> str | None:
    """Dice por qué no se congela un run con alguna posición sin el stop que no se le aceptó.

    El stop se rechazó o se denegó sin haber aún posición, ella se abrió y se cerró, y nadie envió
    otro (`venue.note_unprotected`): en vivo operaría sin él, y el run parece el de una estrategia
    que lo lleva. Si la posición sigue abierta tras el `on_bar`
    siguiente, el run ya falla (`venue.left_naked`).

    Lee la línea del resultado en el registro, como `stops_on_fills`.

    :returns: el motivo para negarse, o None si no hay ninguna.
    """
    run_id, count = result["run_id"], result.get("positions_without_their_stop")
    if count is None:
        if not result.get("stops_sent"):
            return None
        return (
            f"{run_id} sent stops and does not say whether a position ended without one that was "
            f"not accepted (positions_without_their_stop): run it again. {again}"
        )
    if count:
        return (
            f"{run_id}: {stops.unprotected_text(result)}. Live, the strategy would trade without "
            "that protection. It cannot be frozen, and it still counts in M: fix the strategy "
            "(another code, so a new trial)"
        )
    return None


def turns_warnings(result: dict) -> list[str]:
    """Avisa de las vueltas en isolated de un solo fill, sin negarse (principal, 2026-12-27).

    Lee la línea del resultado en el registro, y no los archivos del run. La segunda línea, la de
    una vuelta que dejó el saldo libre a cero. Las otras dos causas no llegan aquí: un run liquidado
    no se congela nunca, y uno al que se le rechazó o recortó una orden por margen, tampoco
    (`margin_rejected`, `margin_canceled`). Esas las dice el aviso del run.
    """
    texts = margin.turns_texts(result, result["status"] == "liquidated")
    return [text for text in texts if text]


def stopped(result: dict, again: str) -> str | None:
    """Dice por qué no se congela un run cuya estrategia se paró por un problema.

    Hold, SmaCross y GridNeutral se paran, sin que el run falle, cuando les rechazan o deniegan
    una orden, y la SmaCross también si el cierre de un giro no deja plana la posición: el run
    queda `ok`, con las cifras de una estrategia que dejó de operar. El rechazo por margen ya lo
    frena `margin_rejected`, que mira lo que denegó el simulador; aquí se mira el motivo que da
    la estrategia (`stop_reason`, que apunta `trials.record_result`), sea el que sea. No bloquea
    el que es su propia regla (STOPS_BY_DESIGN: el stop de un grid que sale de su rango). Un
    resultado de antes de apuntarlo tampoco se congela (lo pesimista).

    :param again: cuándo repetirlo es la misma prueba (`same_trial`).
    :returns: el motivo para negarse, o None si no se paró o se paró por su regla.
    """
    run_id = result["run_id"]
    if "stop_reason" not in result:
        return (
            f"{run_id} does not say whether its strategy stopped (stop_reason, newer than the "
            f"result): run it again. {again}"
        )
    reason = result["stop_reason"]
    if reason is None or reason.split(": ")[0] in STOPS_BY_DESIGN:
        return None
    return (
        f"the strategy of {run_id} stopped trading before the end of its data ({reason}): a "
        "problem, not its own rule, so its figures are those of a strategy that stopped "
        "operating and the run cannot be frozen"
    )


@dataclass(frozen=True)
class Demos:
    """Lo lanzado en las familias de demostración: con qué se reconoce una copia (`elsewhere`).

    Pares (familia de demostración, valor), de todos sus lanzamientos y resultados, también los
    que fallaron o no dieron resultado: sus parámetros se eligieron mirando los datos igual. La
    clave sin el código derivada de cada resultado apuntado antes de ella, de cualquier familia
    (`trials.derived_codeless_key`, Cayi, Dk = c), o por qué no se pudo. Y la huella de las
    rentabilidades diarias de cada resultado de una demo (`returns_print`, Cayi, Dk-2 = 2).
    """

    requests: frozenset[tuple[str, str]]  # lo que pidió cada lanzamiento (`trials.tried`)
    keys: frozenset[tuple[str, str]]  # la `codeless_key` de cada resultado, apuntada o derivada
    paths: frozenset[tuple[str, str]]  # el `strategy.path` de cada lanzamiento
    derived: Mapping[str, str]  # la clave derivada, por run_id, de los resultados sin ella
    underivable: Mapping[str, str]  # por qué no se derivó, por run_id
    blind: frozenset[tuple[str, str, str]]  # (familia, `strategy.path`, run_id) de demos sin clave
    registry: Path  # el directorio del registro, del que se leen las rentabilidades
    returns: frozenset[tuple[str, str, str]]  # (huella, familia, run_id); sin las todo ceros
    # Los resultados de una demo cuyas rentabilidades no están o no se leen, (familia, run_id,
    # por qué): con alguno, `elsewhere` se niega (Dk-3).
    unread: frozenset[tuple[str, str, str]]


def demo_launches(events: Iterable[dict], *, runs: Path, repo: Path, registry: Path) -> Demos:
    """Reúne lo lanzado en las familias de demostración, de los eventos del registro.

    Lo que pidió cada lanzamiento, la ruta de su estrategia, la clave sin el código de cada
    resultado, la apuntada o, si es de antes de apuntarla, la derivada de su run guardado
    (`trials.derived_codeless_key`), y la huella de sus rentabilidades diarias. Se deriva la
    clave de todo resultado sin ella, también fuera de las demos: la candidata de `freeze` puede
    ser una.

    :param events: eventos del registro, de la clase y la familia que sean.
    :param runs: el directorio de los runs, del que se deriva la clave.
    :param repo: un checkout del repo, con el commit de cada run.
    :param registry: el directorio del registro, con las rentabilidades (`returns/`).
    """
    events = list(events)
    launches = {e["run_id"]: e for e in events if e["event"] == "launch"}
    family = {
        e["run_id"]: e["family"]
        for e in events
        if e["event"] == "launch" and e["family"] in trials.DEMO_FAMILIES
    }
    derived, underivable = {}, {}
    for e in events:
        if not keyless(e) or e["run_id"] not in launches:
            continue
        try:
            derived[e["run_id"]] = trials.derived_codeless_key(e, launches[e["run_id"]], runs, repo)
        except ValueError as exc:
            underivable[e["run_id"]] = str(exc)
    results = [e for e in events if e["event"] == "result" and e["run_id"] in family]
    keys = {
        (family[e["run_id"]], e.get("codeless_key") or derived.get(e["run_id"])) for e in results
    }
    prints, unread = set(), set()
    for e in results:
        if e["status"] not in trials.COUNTED:
            continue  # sin rentabilidades: no simuló, o no se apuntó lo simulado
        try:
            fingerprint = returns_print(registry, e)
        except ValueError as exc:
            unread.add((family[e["run_id"]], e["run_id"], str(exc)))
            continue
        if fingerprint is not None:
            prints.add((fingerprint, family[e["run_id"]], e["run_id"]))
    return Demos(
        requests=frozenset(
            (e["family"], trials.tried(e["config"]))
            for e in events
            if e["event"] == "launch" and e["run_id"] in family
        ),
        keys=frozenset((f, k) for f, k in keys if k),
        paths=frozenset(
            (e["family"], e["config"]["strategy"]["path"])
            for e in events
            if e["event"] == "launch" and e["run_id"] in family
        ),
        derived=derived,
        underivable=underivable,
        blind=frozenset(
            (family[r], launches[r]["config"]["strategy"]["path"], r)
            for r in underivable
            if r in family
        ),
        registry=registry,
        returns=frozenset(prints),
        unread=frozenset(unread),
    )


def returns_print(registry: Path, result: dict) -> str | None:
    """Calcula la huella de las rentabilidades diarias de `result` (`trials.write_returns`).

    Las mismas fechas y los mismos valores dan la misma, sin tolerancias (Cayi, Dk-2 = 2,
    cuidado ii): un solo bit distinto en un valor, o un día de más o de menos, da otra. El 0 con
    signo y el NaN, cada uno con un solo valor: son el mismo número. Solo lee la forma que
    escribe `write_returns`: la columna `return` sobre un índice de fechas con zona. Otra se
    podría igualar de más (fechas sin zona, o en una columna), así que no se lee.

    Antes, se quitan los días sin operaciones (a cero, o NaN, que tampoco es una) de las dos
    puntas: la misma demo en una ventana más larga en la que no opera más da la misma serie
    (Dk-4 = b, decidido por Cayi el 2026-12-06; revisor de Dk-2, M-2). Una con operaciones de
    más, no.

    :param registry: el directorio del registro, del que cuelga su `returns`.
    :returns: su sha256, o None si es todo ceros, sin operaciones (o vacía): no reconoce ninguna
        copia (Dk-2, cuidado i).
    :raises ValueError: si no está o no se lee, con el porqué.
    """
    if not result.get("returns"):
        raise ValueError("the result does not name its returns")
    path = registry / result["returns"]
    if not path.exists():
        raise ValueError(f"{path} is not there")
    try:
        frame = pd.read_parquet(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path} cannot be read: {type(exc).__name__}") from exc
    if "return" not in frame or not isinstance(frame.index, pd.DatetimeIndex) or not frame.index.tz:
        raise ValueError(f"{path} is not a return column over dates with a time zone")
    values = frame["return"].to_numpy(dtype=np.float64)
    traded = np.flatnonzero(np.nan_to_num(values) != 0)
    if not traded.size:
        return None
    kept = slice(traded[0], traded[-1] + 1)
    values = np.where(np.isnan(values[kept]), np.nan, values[kept] + 0.0)  # -0.0 + 0.0 = 0.0
    days = frame.index[kept].as_unit("ns").asi8
    return hashlib.sha256(days.tobytes() + b"|" + values.tobytes()).hexdigest()


def keyless(event: dict) -> bool:
    """Dice si `event` es un resultado que llevaría la clave sin el código y no la trae.

    Los `ok` y `liquidated`, y los fallos al apuntar (`record`), que ya simularon.
    """
    return (
        event["event"] == "result"
        and not event.get("codeless_key")
        and (event["status"] in trials.COUNTED or event.get("phase") == "record")
    )


def elsewhere(
    judged: dict[str, judge.Family],
    trial: judge.Trial,
    family: judge.Family,
    demos: Demos,
) -> str | None:
    """Busca otra familia que impida congelar aquí la prueba: una de demostración, o con más M.

    Lo que se lanzó en una familia de demostración no se congela en ninguna, tenga la M que tenga
    (Cayi, 2026-11-26, Pd-4 = "a"): sus parámetros se eligieron mirando los datos, se llame como
    se llame la familia que lo relance. Si no, bastaría copiar el TOML de una demo con otra
    `family`. Se reconoce por cuatro vías:
    - la misma prueba (`trial_key`) en una familia de demostración;
    - la misma prueba con el código de la estrategia que sea (`trials.codeless_key`, con lo
      resuelto y los valores por defecto de la estrategia): reconoce la copia escrita de otra
      forma aunque se edite la estrategia (revisor-b del paso del registro, M-1; Cayi, Dk = a).
      En un resultado de antes de apuntarla, la derivada de su run (`demo_launches`, Dk = c). Si
      la candidata no la tiene ni se deriva, se niega si alguna familia de demostración lanzó su
      misma estrategia (`strategy.path`, que también entra en la clave): hay que repetirla. Si
      no, no puede ser copia de ninguna (revisor de la ronda del sello, M-1). Y si una demo de
      su estrategia no la tiene ni se deriva, tampoco se reconocería su copia: se niega hasta
      relanzar esa demo (lo pesimista);
    - la misma config pedida que un lanzamiento de una (`trials.tried`: estrategia, parámetros,
      instrumento, intervalo, `start`, `end` y cuenta), con el código de la estrategia que sea.
      La `trial_key` lleva el hash de ese código, así que sola dejaría de reconocer la copia en
      cuanto alguien editara la estrategia (revisor del paso del registro, I-1); sirve para un
      lanzamiento de una demo sin resultado o de antes de la clave sin el código. Con un
      lanzamiento que `config.from_dict` ya no lee, sin la cuenta (revisor-b, m-5);
    - las mismas rentabilidades diarias que un resultado de una (`returns_print`: las mismas
      fechas y los mismos valores, sin tolerancias, y ninguna todo ceros; Cayi, Dk-2 = 2). Las tres
      de antes miran lo pedido; esta, lo simulado: reconoce la config escrita de otra forma que
      simula lo mismo (un stop que nunca salta, niveles que el precio no toca). Solo niega: que
      no coincida no aprueba nada. Si faltan las rentabilidades de la candidata o las de una
      demo, se niega, sea cual sea su estrategia (Dk-3).

    Y si otra familia la cuenta con una M de congelar más alta, ya se probó allí, con más pruebas:
    lanzarla en una familia nueva bastaría para juzgarla con un contador a cero. Se congela solo
    en la de M más alta, así que un despiste de etiqueta no la deja sin poder
    congelar en ninguna; con empate, en la de mayor varianza entre pruebas, la del listón más
    alto. Un clon con pruebas nuevas sí se congela, con el aviso a la vista.

    :param demos: lo lanzado en las familias de demostración (`demo_launches`).
    :returns: el motivo para negarse, nombrando la otra familia, o None.
    """
    chosen = "its parameters were chosen by looking at the data"
    never = f"{chosen}, so it is never frozen, in any family"
    others = [
        f
        for f in judged.values()
        if f.name != family.name and any(t.key == trial.key for t in f.trials)
    ]
    demo = next((f.name for f in others if f.name in trials.DEMO_FAMILIES), None)
    if demo is not None:
        return f"the same trial is also a trial of the demonstration family {demo!r}: {never}"
    run_id = trial.result["run_id"]
    codeless = trial.result.get("codeless_key") or demos.derived.get(run_id)
    path = trial.launch["config"]["strategy"]["path"]
    demo = next((d for d, p in sorted(demos.paths) if p == path and d != family.name), None)
    if codeless is None and demo is not None:
        why = demos.underivable.get(run_id, "it was not tried")
        return (
            f"the result of {run_id} has no key without the strategy code (it was recorded "
            f"before it) and it cannot be derived ({why}), and the demonstration family {demo!r} "
            "launched its strategy, so a copy of one of its trials written another way could "
            f"not be recognised: run it again. {same_trial(trial)}"
        )
    demo = next((d for d, k in sorted(demos.keys) if k == codeless and d != family.name), None)
    if demo is not None:
        return (
            f"the same trial was run in the demonstration family {demo!r} (the same resolved "
            f"parameters, days and account, whatever the strategy code was then): {never}"
        )
    config = trial.launch["config"]
    # Sin la cuenta es como queda apuntado el lanzamiento de una demo que ya no se lee.
    asked, bare = trials.tried(config), trials.tried(config, account=False)
    found = next(
        (d for d in sorted(demos.requests) if d[1] in (asked, bare) and d[0] != family.name), None
    )
    if found is not None:
        demo, match = found
        same = (
            "start, end and account"
            if match == asked != bare
            else "start and end; that launch no longer reads as a config, so its account is "
            "not compared"
        )
        return (
            f"the same config was launched in the demonstration family {demo!r} (the same "
            f"strategy, parameters, instrument, bar, {same}, whatever the strategy code was "
            f"then): {never}"
        )
    blind = next(
        ((d, r) for d, p, r in sorted(demos.blind) if p == path and d != family.name), None
    )
    if blind is not None:
        demo, run = blind
        return (
            f"the result of {run} in the demonstration family {demo!r} has no key without the "
            f"strategy code and it cannot be derived ({demos.underivable[run]}), and it ran this "
            "strategy, so a copy of it written another way could not be recognised: launch that "
            "demo again (its config is in configs/demo/) and freeze again"
        )
    copied = copied_returns(trial, family, demos, never)
    if copied is not None:
        return copied
    top = max(others, key=lambda f: (f.m_with_pending, f.var), default=None)
    if top is None or (top.m_with_pending, top.var) <= (family.m_with_pending, family.var):
        return None
    tie = (
        " and a higher variance across trials"
        if top.m_with_pending == family.m_with_pending
        else ""
    )
    return (
        f"the same trial was also tried in family {top.name!r}, with M = {top.m_with_pending} "
        f"(here {family.m_with_pending}){tie}: freeze it there, in the family with the highest M "
        "among those that tried it (on a tie, the highest variance: the higher bar)"
    )


def copied_returns(
    trial: judge.Trial, family: judge.Family, demos: Demos, never: str
) -> str | None:
    """Busca un resultado de una demo de otra familia con las mismas rentabilidades que `trial`.

    Si faltan las de una demo o las de `trial`, se niega igual, sea cual sea su estrategia: la
    serie no sabe de estrategias, y la copia de una demo sin ellas no se reconocería
    (Dk-3; como con `Demos.blind`).

    :param never: por qué no se congela lo de una demo, para el final del motivo.
    :returns: el motivo para negarse, o None si no coincide con ninguna o la serie de `trial` es
        todo ceros.
    """
    run_id = trial.result["run_id"]
    unread = next(((d, r, w) for d, r, w in sorted(demos.unread) if d != family.name), None)
    if unread is not None:
        demo, run, why = unread
        return (
            f"the returns of {run} in the demonstration family {demo!r} are missing or cannot be "
            f"read ({why}), so a copy of it by its daily returns could not be recognised: "
            "restore them from the last snapshot (docs/backtest.md, "
            '"Restaurar desde la foto") or ask Cayi'
        )
    try:
        fingerprint = returns_print(demos.registry, trial.result)
    except ValueError as exc:
        return (
            f"the returns of {run_id} are missing or cannot be read ({exc}), so they cannot be "
            "compared with those of the demonstration families: "
            'restore them from the last snapshot (docs/backtest.md, "Restaurar desde la foto") '
            f"or run it again. {same_trial(trial)}"
        )
    if fingerprint is None:
        return None
    # Con varias, el resultado más reciente (el run_id empieza por cuándo se lanzó): el que
    # enseña la vista, no uno ya sustituido (revisor de Dk-2, m-5).
    found = max(
        ((r, d) for p, d, r in demos.returns if p == fingerprint and d != family.name),
        default=None,
    )
    if found is None:
        return None
    run, demo = found
    return (
        f"the result of {run_id} has the same daily returns as {run} in the demonstration "
        f"family {demo!r} (the same days and the same values, to the last bit: whatever its "
        f"config says, it simulates the same): {never}"
    )


@dataclass(frozen=True)
class Strategy:
    """La estrategia de una prueba tal como está ahora en este checkout."""

    not_in_git: str | None  # por qué no está en git, si no lo está
    sha256: str | None  # su hash de ahora; None si ya no existe


def strategy_now(path: str) -> Strategy:
    """Mira la estrategia `path` en este checkout: si está en git y su hash de ahora.

    Solo si está en STRATEGIES: buscar su módulo importa sus paquetes padre, y `path` sale del
    registro. Con uno manipulado, mirarlo (también el panel, con un GET) ejecutaría el código de
    cualquier paquete instalado.
    """
    if not path.startswith(f"{STRATEGIES}."):
        return Strategy(f"the strategy {path} is not in {STRATEGIES}: it cannot be frozen", None)
    return Strategy(not_in_git(path), current_strategy_sha256(path))


def not_in_git(path: str) -> str | None:
    """Dice por qué la estrategia `path` no está en git en este checkout, si no lo está.

    Si no, lo congelado apuntaría a un código que nadie más puede repetir.
    """
    try:
        module = trials.strategy_file(path).resolve()
    except ModuleNotFoundError:
        return f"the strategy {path} no longer exists"
    if not module.is_relative_to(store.REPO):
        return f"the strategy {path} is outside the repo ({module}): it cannot be frozen"
    try:
        rel = str(module.relative_to(store.REPO))
        git("ls-files", "--error-unmatch", "--", rel, repo=store.REPO)
    except subprocess.CalledProcessError:
        return f"the strategy {path} is not in git ({module}): commit it first"
    return None


def current_strategy_sha256(path: str) -> str | None:
    """Calcula el hash de la estrategia `path` tal como está ahora; None si ya no existe."""
    try:
        return trials.strategy_sha256(path)
    except ModuleNotFoundError:
        return None


def dsr_with_pending(trial: judge.Trial, family: judge.Family) -> float | None:
    """Calcula el DSR de la prueba con la M de congelar: la de la familia más las pruebas en curso.

    Lanzadas sin resultado o planeadas en un barrido sin lanzar: si no, congelar
    mientras sigue un barrido daría un listón más bajo del que habrá al acabar. None sin Sharpe.
    """
    r = trial.result
    if r["sr"] is None:
        return None
    return selection.dsr(
        r["sr"], r["t"], r["skew"], r["kurtosis"], family.m_with_pending, family.var
    )


def record(
    trial: judge.Trial,
    family: judge.Family,
    dsr: float,
    frozen_id: str,
    name: str,
    at: pd.Timestamp,
    commit: str,
    head: str | None,
    earlier: attempts.History,
) -> dict:
    """Construye el contenido del archivo congelado.

    :param dsr: el de la prueba con la M de congelar (`dsr_with_pending`).
    :param frozen_id: su id (`trials.new_id`), dentro de lo que se sella.
    :param at: la hora de congelar, en UTC, la de su id.
    :param commit: el commit sobre el que se congela (el del archivo vendrá después).
    :param head: la cabeza de la cadena del registro que se leyó para juzgar.
    :param earlier: los intentos anteriores de la prueba (`attempts.history`), que dejan congelar.
    """
    r = trial.result
    return {
        "id": frozen_id,
        "name": name,
        "frozen_at": at.isoformat(),  # reloj local: el ancla es el sello
        "commit": commit,
        "run_id": r["run_id"],
        "trial_key": trial.key,
        "strategy_sha256": r["strategy_sha256"],
        "simulator_sha256": r["simulator_sha256"],
        # El del tramo leído o, en los de antes de Ef-7a, el de los archivos (judge.data_identity).
        **{k: r[k] for k in ("data_read_sha256", "data_sha256") if k in r},
        # La pedida: las reglas, no los valores resueltos. Con las de Hyperliquid con que se
        # simuló (`rules`), que son las que usan su banda y su incubación (Ver-1 = a).
        "config": trial.launch["config"],
        # Esa fila entera, como la apuntó su resultado: desde cuándo regía, dónde lo dice
        # Hyperliquid y cuándo se midió. La tabla puede cambiar después; esto, no.
        "rules": r["rules"],
        "family": {
            "name": family.name,
            "m": family.m,  # con sus papeles (Pap-2 = b)
            "papers": len(family.papers),
            "in_progress": family.m_with_pending - family.m,
            "m_with_pending": family.m_with_pending,  # la M del listón al congelar
            "m_all": family.m_all,
            "var_sr": family.var,
            "sr0": selection.expected_max_sr(family.m_with_pending, family.var),
            "effective_n": family.effective_n,
        },
        "trial": {
            **{k: r[k] for k in ("sr", "sharpe", "t", "skew", "kurtosis", "psr")},
            "dsr": dsr,
            "break_n": trial.break_n,
        },
        "warnings": [*family.warnings, *turns_warnings(trial.result)],
        "registry": "trials",  # el común (check_where), relativo al repo: sin rutas de la máquina
        "registry_head": head,  # la cadena hasta aquí: lo que se sabía al congelar
        # Inc-10 = a': la cadena de la incubación al congelar, que desde aquí no se recorta sin
        # que se note, y las veces que esta prueba ya se congeló, con cómo acabó cada una (sin
        # arrancar, o sin veredicto por huecos: con sus cifras). Vacía en un primer intento.
        "incubation_head": earlier.head,
        "previous_attempts": earlier.sealed(at),
        "incubation": incubation(trial.launch["config"]["data"], r["simulator_sha256"]),
    }


def measured(row: dict, at: pd.Timestamp) -> str:
    """Dice cuándo se midieron por última vez las reglas de Hyperliquid que rigen al congelar.

    La congelada sella esas reglas para los 182 días de su incubación: si Hyperliquid cambió una
    y nadie lo vio, se sella una fila vieja. Medirlas son dos consultas públicas (`meta` y
    `userFees`; docs/backtest.md, "Las reglas de Hyperliquid, con fecha").

    :param row: la fila en vigor (`hl_rules.current`).
    :param at: la hora de congelar, en UTC.
    """
    days = (at.tz_convert("UTC").date() - pd.Timestamp(row["measured"]).date()).days
    ago = "today" if days == 0 else "1 day ago" if days == 1 else f"{days} days ago"
    if days < 0:  # no lo deja la tabla (`hl_rules.problems`); si llegara, que no diga "today"
        ago = "in the future"
    return (
        f"the Hyperliquid rules in force (since {row['since']}) were last measured on "
        f"{row['measured']}, {ago}: its incubation is sealed with them, so check that they still "
        "hold (meta and userFees.feeSchedule) and update hl_rules.toml if they do not"
    )


def incubation(data: dict, simulator: str) -> dict:
    """Construye las reglas con que se juzgará la incubación de una congelada.

    Van dentro de lo congelado, y el sello las cubre: si se fijaran después, se podrían elegir
    viendo ya los datos grabados. Sus cálculos, en la ronda de incubación; qué
    significa cada campo, en docs/backtest.md.

    :param data: la sección `data` de su config pedida (instrumento e intervalo).
    :param simulator: el hash del simulador de su resultado, con el que se calculará la banda.
    """
    bar = data["bar"]
    days = INCUBATION_DAYS.get(bar, DEFAULT_INCUBATION_DAYS)
    return {
        "instrument": "BTC-USD-PERP.HYPERLIQUID",  # lo grabado, nunca lo de antes del sello
        "start": "next_bar_after_latest_stamp",  # timestamp.first_bar, fijado al congelar
        "days": days,
        "days_from": "decided" if bar in INCUBATION_DAYS else "default",
        # La banda de referencia: la congelada relanzada desde muchas fechas de inicio, cada
        # `every_days` desde la primera barra del catálogo. Con sus datos y su simulador, no con los
        # de la incubación ni los de ese día: hay años de ventanas, y es la
        # simulación que dio el DSR.
        "reference": {
            "from": "catalog_start",
            "every_days": 7,
            "days": days,
            "instrument": data["instrument"],
            "catalog": Data.catalog,  # el de verdad: `freeze` se niega con otro (`catalog`)
            "simulator_sha256": simulator,
            # Como `method` de numpy.percentile: entre los dos vecinos, el pesimista. La
            # rentabilidad suspende por debajo de su p5: el más alto. El drawdown, más hondo que el
            # p95 de las profundidades (-max_drawdown): el más bajo. La revisión, por encima del
            # p95 de la rentabilidad: el más bajo, que abre más.
            "percentile_method": {
                "total_return_p5": "higher",
                "drawdown_depth_p95": "lower",
                "total_return_p95": "lower",
            },
        },
        "metrics": ["total_return", "max_drawdown"],
        # Una cola. Con drawdown, "deeper" es más hondo (max_drawdown es negativo). Solo él
        # suspende antes de tiempo: nunca mejora con los días, y la rentabilidad sí.
        "fail": [
            {"metric": "total_return", "below_percentile": 5, "early": False},
            {"metric": "max_drawdown", "deeper_than_percentile": 95, "early": True},
        ],
        "review": [{"metric": "total_return", "above_percentile": 95}],
        # Cayi, Ver-1 = a (2026-12): si Hyperliquid cambia una regla a mitad de incubación,
        # manda el veredicto con las reglas selladas, las de la congelada y su banda. Las cifras
        # con las reglas del día del veredicto son secundarias: informan, nunca juzgan. Escrito
        # antes, para no elegir después el que salga bien.
        "verdicts": {"primary": "sealed_rules", "secondary": "current_rules"},
        "gaps": gap_rule(days),
    }


def gap_rule(days: int) -> dict:
    """Construye la regla de huecos de una incubación de `days` días, solo como datos.

    Contarlos y juzgar, en la ronda de incubación; qué significa cada campo, en docs/backtest.md.
    """
    return {
        # Cayi, Hu-1 = a (2026-11-30): cada minuto de 1m de Hyperliquid de la ventana entera, haya o
        # no vela de la estrategia. Un minuto es el que abre en él: los que abren en
        # [start, start + days), con `start` el cierre de la primera barra, lo que simula el
        # runner (sus velas, con `ts_event` en (start, start + days]).
        "unit": "1m",
        "instrument": "BTC-USD-PERP.HYPERLIQUID",
        "counted_over": "calendar",
        "minutes_opening_in": "[start, start + days)",
        # Cada minuto, una sola clase: la del origen de su vela en el catálogo. Sin vela o
        # reconstruido (que se sigue simulando: solo cuenta para el tope), hueco; de la API o
        # rellenado con lo grabado por el servidor, limpio (Gr = a). Lo grabado sin cuadrar nunca
        # entra en el catálogo (docs/datos.md, "Solo lo cuadrado, y solo para rellenar huecos"):
        # ese minuto ya es uno de los cuatro.
        "classified_by": "catalog_bar_source",
        "classes": {
            "missing": "gap",
            "reconstructed": "gap",
            "official": "clean",
            "recorded": "clean",
        },
        # Revisor del paso 2 de la incubación, m-3 (2026-12-04): el minuto que no cabe en ninguna
        # de las cuatro, porque sus registros se contradicen (`unclassified` en `gaps.count`), o
        # el de una clase que `classes` no nombre, es hueco. Lo pesimista, y dentro del sello.
        "otherwise": "gap",
        "max_share": MAX_GAP_PERCENT / 100,  # informativa (un float): manda `max_gap_minutes`
        # El entero que manda, redondeado hacia abajo y calculado sin flotantes.
        "max_gap_minutes": days * 1440 * MAX_GAP_PERCENT // 100,
        # Cayi, Hu-3 = a: pasar el tope da "sin veredicto" (no "anulada"), y para siempre: esa
        # congelada no aprueba nunca. Pero un suspenso pesa más: suspende, haya los huecos que haya.
        "above_max": "void",
        # Cayi, Hu-4 = a (2026-12-03): el `void`, solo en el veredicto final, al acabar la
        # ventana; antes, el panel avisa si va camino de pasarse. La cuenta sube y baja con cada
        # `--pull`, que rellena con lo grabado lo que la API ya no sirve (docs/backtest.md).
        "early": False,
        "void_never_passes": True,
        "fail_outranks_void": True,
    }


# El comando viejo (hasta Cli-1) sale con error y dice el nuevo, sin hacer nada más: si saliera
# con 0, quien lo copie de un mensaje antiguo creería que recuperó la huérfana.
if __name__ == "__main__":
    raise SystemExit("moved: run `python -m cayiforge.backtest freeze --recover <id>`")
