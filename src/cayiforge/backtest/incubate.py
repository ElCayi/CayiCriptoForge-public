"""Incuba una congelada: la repite sobre lo grabado de Hyperliquid y la juzga con su banda.

    python -m cayiforge.backtest incubate <id>
    python -m cayiforge.backtest incubate --all     # las del árbol sin veredicto, una a una
    python -m cayiforge.backtest incubate <id> --retire "<motivo>"   # la retira para siempre

Cada llamada mira cómo va (docs/backtest.md, "Incubación"): `timestamp.require`, que sus
intentos anteriores sellados siguen siendo los de la cadena (`attempts.changed`, Inc-10), la banda
de referencia (la apuntada o, si aún no la tiene, la calcula: Inc-8), el run en el modo de
incubación desde `start` con lo que haya en el catálogo, la cuenta de huecos (`gaps.count`) y el
juez (`verdict.judge`); el veredicto final repite antes unas pocas ventanas de la banda (Inc-11).
La banda la empieza ya la orden que congela (`band_now`). Arranca y cierra atada a GitHub (Inc-2 =
b, `timestamp.pushed`): la llamada que apunta el `start` y la que escribe el veredicto preguntan
al remoto, con un toque de la llave cada una; las de en medio, solo lo local. Todo va a la cadena
`incubation.jsonl`, junto al registro de pruebas:

- `band_header`, antes de calcular la banda: su cabecera, sobre la que se mide el plazo de Inc-8;
- `start`, una vez: dónde empieza y acaba, con qué banda (el sha256 de su línea) y las cabezas
  de `main` y `registro` en GitHub al arrancar;
- `check`, en cada llamada sin veredicto: lo visto hasta la última vela, los huecos y los
  registros con que se contaron (tamaño y sha256: el siguiente comprueba que no encogen);
- `verdict`, el veredicto, una vez: suspenso temprano por el drawdown o, al final, `pass`,
  `fail`, `review` o `void`. Después, cada llamada solo lo enseña;
- en los dos, `rules_changed`: las filas de la tabla de reglas de Hyperliquid que entraron
  tras el sello (`hl_rules.entered`). Un cambio de reglas no para nada: el run
  sigue con las selladas, que es lo que juzga (Ver-1 = a). Y en el `verdict`, `secondary`: las
  cifras de la misma ventana con las reglas de ese día, si no son las selladas. Informan;
- `retired`, a mano (`retire`, Inc-12 = c): la congelada, retirada para siempre con su motivo.
  Después no se escribe nada más de ella.

No son pruebas: el run no pasa por `runner.run`, así que no mueve la M ni la V
de ninguna familia, y no se guarda en `runs/`.

Fuera del hash del simulador (simulator.SIMULATOR): no mueve el resultado de ningún backtest.
"""

import dataclasses
import fcntl
import hashlib
import inspect
import json
import sys
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import pyarrow.dataset as ds

from cayiforge.backtest import (
    attempts,
    band,
    chain,
    config,
    gaps,
    hl_rules,
    runner,
    store,
    timestamp,
    trials,
    verdict,
)
from cayiforge.backtest.config import RunConfig
from cayiforge.data import ledger, reconstruct
from cayiforge.data.bars import INTERVALS, bar_type

# Los eventos de este módulo en la cadena; sus nombres, en chain.py, que el panel lee sin el
# runner (Inc-10).
START, CHECK, VERDICT = chain.START, chain.CHECK, chain.VERDICT
GITHUB = "github"  # en `start` y `verdict`: las cabezas de GitHub al apuntarlos (`timestamp.Heads`)
# Tras apuntar algo que GitHub tiene que llevar antes de seguir (la banda, el `start`): la foto y
# el push, que teclea Cayi (docs/equipo.md, "Push").
PUSH = (
    "take a snapshot (scripts/snapshot-registry.sh), push it with main (`git push origin main "
    "registro`) and run it again"
)
HEADER = chain.HEADER  # la cabecera de la banda, apuntada antes de calcularla (Inc-8)
FUNDING = "funding"  # en `reach`, junto a los intervalos: el funding de Hyperliquid
FREEZE_FIELDS = ("commit", "run_id", "name")  # de su evento `freeze`: cómo congelarla otra vez
PULLED = {
    "catalog_start",
    "catalog_end",
    "windows",
    "data",
}  # de la cabecera: lo que mueve un --pull
LOCKS = ".incubate"  # los candados, uno por congelada; con punto: la foto del registro no los lleva
# Inc-11: cuántas ventanas de la banda repite el veredicto final. Cada
# una cuesta lo que una de la banda (1-2 h las 334, unos 10-20 s cada una, sin medir) y se paga
# una vez por congelada. Con 10 de 334, una banda con el 5 % de sus ventanas retocadas (las que
# mueven un p5) se descubre 4 de cada 10 veces, y con el 10 %, 6 de cada 10; un simulador que no
# repite sus cifras, casi siempre. Comprueba que el simulador repite, no que nadie haya retocado
# la banda (Inc-11b = a, Cayi, 2026-12-11; la tabla, en docs/backtest.md): eso lo protege el ancla
# (`timestamp.pushed`: la línea de la banda y la del `start`, en la foto de GitHub). Provisional:
# la cifra, tras medir una ventana real en el ensayo del paso 5.
RECHECKED = 10
LOGS = (reconstruct.LOG, ledger.PULLS_LOG, ledger.FILLS_LOG)  # con los que se cuentan los huecos
# Del run, además de sus cifras, lo que da contexto a los huecos. `unwatched_minutes`, solo eso:
# en el modo de incubación no cuenta los minutos sin ninguna vela (revisor de Inc-4, m-4); los
# huecos los cuenta `gaps.count`.
RUN_CONTEXT = (
    "gap_minutes_coarse",
    "gap_closes_flat",
    "gap_minutes_unexecuted",
    "unwatched_minutes",
)
# Y si la congelada envía stops o takes, qué fue de ellos, lo que hicieron en las velas gruesas de
# esos huecos, y las idas y vueltas que se saltaron su stop dentro de una vela, con lo que se estima
# que la mejoraron (`stops.Tally`). Solo informa, y sin ellos no está ni en el evento.
STOP_CONTEXT = (
    "stops_filled",
    "takes_filled",
    "stops_missed",
    "stops_rejected",
    "coarse_stop_minutes",
    "coarse_stop_minutes_answered",
    "coarse_stops_filled",
    "coarse_takes_filled",
    "coarse_stops_pnl",
    "stops_sent_on_fills",
    "positions_without_their_stop",
    "first_position_without_its_stop",
    "round_trips_past_stop",
    "round_trip_estimate",
    "round_trip_estimate_share",
)


# Lo que se dice de una congelada o de un papel que revienta. El simulador falla también por lo que
# hizo la estrategia (un stop rechazado que la dejó sin protección, una orden que no modela), y aquí
# no se distingue de un fallo suyo: el error lo dice (docs/caducidades.md).
CRASHED = (
    "crashed, not a refusal (if the error says what the strategy did, it is the strategy that has "
    "to change, and it will fail the same way every time; if not, it is a bug in the program)"
)


class Refused(ValueError):
    """`incubate` se niega: dice por qué y, si lo hay, qué hacer.

    `code`, el de la negativa que se apunta (`chain.REFUSALS`); None, si no se apunta: antes de
    que exista la congelada, sin su candado, con la cadena misma rota o ya apuntada en un `check`.
    """

    def __init__(self, reason: str, code: str | None) -> None:
        """La negativa, con su motivo y su `code`."""
        super().__init__(reason)
        self.code = code


@dataclass(frozen=True)
class Outcome:
    """Lo que hizo una llamada: lo que apuntó, el veredicto (de ahora o de antes) y qué decir."""

    written: list[dict]
    verdict: dict | None  # el evento `verdict` de la congelada, si ya lo tiene
    lines: list[str]
    waiting: tuple[str, str] | None = None  # sin `check` porque toca esperar: su `code` y qué dijo


def command(frozen_id: str) -> str:
    """El subcomando `incubate <id>`: lo que dice, o `SystemExit` con el motivo si se niega."""
    try:
        return "\n".join(incubate(frozen_id).lines)
    except ValueError as exc:
        raise SystemExit(said(frozen_id, exc)) from None


# Cómo acabó cada congelada en `incubate --all` (`Summary.state`): con su veredicto, con un
# `check`, esperando (una negativa cuyo `code` es de esperar, `chain.REFUSALS`), negada, o una
# excepción imprevista, que no es una negativa sino un fallo, del programa o de la estrategia
# (`CRASHED`; revisor de la tanda A, m-3). `error` y no `failed` (revisor de la tanda B, m-A1):
# `failed` es ya el `code` de una negativa por un `ValueError` llano, que sale como `refused`.
VERDICT_STATE, CHECKED, WAITING, REFUSED, ERROR = (
    "verdict",
    "check",
    "waiting",
    "refused",
    "error",
)


@dataclass(frozen=True)
class Summary:
    """Cómo acabó una congelada en `incubate --all`: su estado y lo último que dijo."""

    frozen_id: str
    state: str  # VERDICT_STATE, CHECKED, WAITING, REFUSED o ERROR
    said: str


@dataclass(frozen=True)
class Round:
    """Una pasada de `incubate --all`: dónde miró, cómo acabó cada una y qué se saltó."""

    folder: Path  # la carpeta de congeladas que miró
    found: int  # cuántos .json halló en ella
    rows: list[Summary]  # las que lanzó, en orden
    judged: list[str]  # saltadas: ya tienen su `verdict` en la cadena (revisor, m-9)
    retired: list[str]  # saltadas: retiradas (Inc-12)
    # Del registro, sin veredicto, sin su .json en este checkout (revisor, m-5): con el commit
    # de su `freeze` fuera de HEAD (este checkout va por detrás, o es otra rama) o en HEAD
    # (revertida aquí).
    elsewhere: list[str]
    reverted: list[str]

    @property
    def failed(self) -> bool:
        """Si alguna se negó con algo que esperar no arregla, o reventó: `--all` sale con error."""
        return any(s.state in (REFUSED, ERROR) for s in self.rows)


def all_command() -> str:
    """El subcomando `incubate --all`: el resumen, o `SystemExit` con él si alguna no es de esperar.

    Lo de cada una, según llega; el resumen, al final (`incubate_all`). Si no puede empezar (la
    cadena rota), `SystemExit` con el motivo, sin traceback (revisor de la tanda A, m-2).
    """
    try:
        went = incubate_all(say=print)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    text = "\n".join(summary_lines(went))
    if went.failed:
        raise SystemExit(text)
    return text


def incubate_all(
    repo: Path | None = None,
    root: Path | None = None,
    now: pd.Timestamp | None = None,
    remote: str = timestamp.REMOTE,
    say: Callable[[str], None] | None = None,
) -> Round:
    """Incuba, una a una, las congeladas del árbol sin veredicto (tanda A del punto 4, A3).

    Las de `configs/frozen/` de `repo`, por su id (en el orden en que se congelaron), salvo las que
    ya tienen su `verdict` en la cadena: cada una con el mismo `incubate <id>`, con sus preguntas
    a GitHub (un toque cada una, las que lo pidan). Una que se niega, o que falla con cualquier
    excepción, no para a las demás (revisor de la tanda A, m-3): va al resumen con su estado (de
    esperar o no, por su `code`: m-6) y lo que dijo; la que revienta con una excepción imprevista,
    como `error` y con su traza, sin dejar ninguna negativa en la cadena (es un fallo, del
    programa o de la estrategia, no una negativa; revisor de la tanda B, m-A1). Lo de `incubate`
    con todas sus garantías, una vez por congelada; esto solo las recorre. Además dice las del
    registro sin veredicto que no están en este checkout (m-5).

    :param now: la hora de cada llamada (los tests la fijan); por defecto, la de cada una.
    :param say: a quién se le dice lo de cada una según llega (la línea de comandos, `print`).
    :returns: la pasada: cómo acabó cada una y qué se saltó.
    :raises Refused: si la cadena no cuadra: sin ella, no se sabe cuáles tienen veredicto.
    """
    repo = repo or store.REPO
    root = root or trials.location()
    read = chain.read(root)
    if read.problems:
        raise Refused(f"{root / band.LOG}: {'; '.join(read.problems)}", None)
    folder = repo / trials.FROZEN
    found = sorted(p.stem for p in folder.glob("*.json"))
    rows, judged, retired = [], [], []
    for frozen_id in found:
        recorded = chain.of(frozen_id, read) if trials.ID.fullmatch(frozen_id) else None
        if recorded is not None and recorded.verdict is not None:
            judged.append(frozen_id)
            continue
        if recorded is not None and recorded.retired is not None:
            retired.append(frozen_id)
            continue
        summary, lines = one(frozen_id, repo, root, now, remote)
        rows.append(summary)
        if say is not None:
            say("\n".join([f"== {frozen_id}", *(lines or [summary.said]), ""]))
    elsewhere, reverted = not_here(repo, root, read, set(found))
    return Round(folder, len(found), rows, judged, retired, elsewhere, reverted)


def one(
    frozen_id: str, repo: Path, root: Path, now: pd.Timestamp | None, remote: str
) -> tuple[Summary, list[str]]:
    """Una congelada de `incubate --all`: cómo acabó y lo que dijo, sin dejar escapar nada.

    Lo que dijo, de una que revienta: su traza entera, como la daría `incubate <id>` solo.
    """
    try:
        outcome = incubate(frozen_id, repo, root, now, remote)
    except (ValueError, SystemExit) as exc:
        waits = chain.REFUSALS.get(code_of(exc) or "", False)
        return Summary(frozen_id, WAITING if waits else REFUSED, reason_of(frozen_id, exc)), []
    except Exception as exc:  # cualquiera: una que revienta no tapa a las de después (m-3)
        said = f"incubate {frozen_id} {CRASHED}: {failure(exc)}"
        return Summary(frozen_id, ERROR, said), [said, *traceback.format_exception(exc)]
    state = CHECKED
    if outcome.verdict is not None:
        state = VERDICT_STATE
    elif outcome.waiting is not None:
        state = WAITING
    return Summary(frozen_id, state, outcome.lines[-1]), outcome.lines


def failure(exc: BaseException) -> str:
    """Una excepción como se escribe: su tipo y su mensaje."""
    return f"{type(exc).__name__}: {exc}"


def not_here(
    repo: Path, root: Path, read: chain.Chain, found: set[str]
) -> tuple[list[str], list[str]]:
    """Las congeladas del registro sin veredicto cuyo .json no está en `repo` (revisor, m-5).

    Por los eventos `freeze` del registro: desde un checkout que va por detrás de `main` (un
    worktree de carril), `--all` no las vería sin decirlo. Las parte por el commit de su
    `freeze`: fuera de HEAD (este checkout va por detrás, o es otra rama) o en HEAD (revertida
    aquí: si no arrancó, es lo que pide congelar otra vez). Sin las que ya se congelaron otra vez
    (`attempts.successor`): no queda nada que hacer con ellas, y listarlas invitaba a retirarlas,
    que mataría al intento nuevo (revisor de la tanda B, M-A1).

    :returns: las de fuera de HEAD y las revertidas, por su id.
    """
    elsewhere, reverted = [], []
    events = trials.read(root).events
    for e in events:
        frozen_id = e.get("id")
        if e.get("event") != "freeze" or not isinstance(frozen_id, str) or frozen_id in found:
            continue
        if not trials.ID.fullmatch(frozen_id):
            continue
        recorded = chain.of(frozen_id, read)
        if recorded.verdict is not None or recorded.retired is not None:
            continue
        if attempts.successor(frozen_id, events) is not None:
            continue
        commit = e.get("commit")
        here = (
            isinstance(commit, str)
            and trials.git_bytes(repo, "merge-base", "--is-ancestor", commit, "HEAD") is not None
        )
        (reverted if here else elsewhere).append(frozen_id)
    return elsewhere, reverted


def summary_lines(went: Round) -> list[str]:
    """El resumen de `incubate --all`: dónde miró, una línea por congelada y lo que se saltó."""
    out = [f"looked in {went.folder}: {went.found} .json"]
    if went.judged:
        out.append(f"{len(went.judged)} with a verdict, skipped: {', '.join(went.judged)}")
    if went.retired:
        out.append(f"{len(went.retired)} retired, skipped: {', '.join(went.retired)}")
    if went.rows:
        width = max(len(s.state) for s in went.rows)
        out += [
            f"{len(went.rows)} frozen without a verdict:",
            *(f"  {s.frozen_id}  {s.state:<{width}}  {s.said.splitlines()[0]}" for s in went.rows),
        ]
    else:
        out.append("no frozen config without a verdict here: nothing to incubate")
    if went.elsewhere:
        out.append(
            f"not in this checkout ({len(went.elsewhere)}, without a verdict; the commit of their "
            "freeze is not in HEAD: this checkout is behind main, or on another branch): "
            + ", ".join(went.elsewhere)
        )
    if went.reverted:
        out.append(
            f"reverted here ({len(went.reverted)}, without a verdict; the commit of their freeze "
            "is in HEAD), not incubated: " + ", ".join(went.reverted)
        )
    return out


def said(frozen_id: str, exc: ValueError) -> str:
    """Una negativa, como la dice la línea de comandos: la nuestra, tal cual; otra, con su tipo.

    Sin traceback (revisor del paso 4, m-3): cualquier `ValueError` de lo que se llama, también
    uno llano del runner, del juez o de las cifras.
    """
    ours = Refused | band.Refused | verdict.Unjudgeable | gaps.CannotCount | timestamp.NotPushed
    if isinstance(exc, ours):
        return str(exc)
    return f"incubate {frozen_id} failed: {type(exc).__name__}: {exc}"


def incubate(
    frozen_id: str,
    repo: Path | None = None,
    root: Path | None = None,
    now: pd.Timestamp | None = None,
    remote: str = timestamp.REMOTE,
) -> Outcome:
    """Mira cómo va la incubación de la congelada `frozen_id`, la juzga y lo apunta.

    Se niega, sin apuntar nada, si `timestamp.require` la rechaza (su `SystemExit`), si su
    bloque `incubation` pide un juicio que `verdict` no sabe hacer, si los intentos anteriores
    de su prueba ya no son los que lleva sellados (`attempts.changed`), si el simulador o la
    estrategia no son los suyos, si su banda no está o no vale (Inc-8), si lo apuntado de ella no
    casa (otro `start`, otra banda, dos veredictos) o si un registro de huecos encogió. Y no
    arranca si no está subida a GitHub (`timestamp.pushed`, Inc-2 = b); en el veredicto que
    cierra, si GitHub no lo confirma, apunta un `check` en su lugar y lo dice.

    :param repo: el checkout con la congelada (`configs/frozen/<id>.json`) y el catálogo de su
        `reference`; por defecto, este.
    :param root: el directorio del registro de pruebas y de `incubation.jsonl`; por defecto,
        `trials.location()`.
    :param now: la hora de la llamada (los tests la fijan); por defecto, la de ahora.
    :param remote: a quién se pregunta si está subida. Solo los tests pasan otro: la línea de
        comandos (`command`) no lo expone.
    :raises timestamp.NotPushed: si no arranca por lo que dice (o no dice) GitHub.
    """
    repo, path = located(frozen_id, repo)
    root = root or trials.location()
    now = now or pd.Timestamp.now(tz="UTC")
    with locked(root, frozen_id):
        try:
            outcome = incubate_locked(path, repo, root, now, remote)
        except (ValueError, SystemExit) as exc:
            if (code := code_of(exc)) is not None:
                refusal(frozen_id, root, repo, code, reason_of(frozen_id, exc))
            raise
        waiting = outcome.waiting
        if waiting is not None and (line := refusal(frozen_id, root, repo, *waiting)):
            outcome.written.append(line)
        return outcome


def code_of(exc: ValueError | SystemExit) -> str | None:
    """El `code` de una negativa de `incubate` (`chain.REFUSALS`); None, si no se apunta.

    La de `timestamp.require` (su `SystemExit`), `frozen_checks`; las que lo llevan (`Refused`,
    `band.Refused`, `timestamp.NotPushed`), el suyo; la de un juicio que `verdict` no sabe hacer,
    `unjudgeable`; cualquier otro `ValueError` (el runner, el juez, las cifras), `failed`.
    """
    if isinstance(exc, SystemExit):
        return "frozen_checks"
    if isinstance(exc, Refused | timestamp.NotPushed):
        return exc.code
    if isinstance(exc, band.Refused):
        return exc.code or "band_failed"
    return "unjudgeable" if isinstance(exc, verdict.Unjudgeable) else "failed"


def reason_of(frozen_id: str, exc: ValueError | SystemExit) -> str:
    """Lo que dice una negativa, como lo dice la línea de comandos (`said`)."""
    return str(exc.code) if isinstance(exc, SystemExit) else said(frozen_id, exc)


def refusal(frozen_id: str, root: Path, repo: Path, code: str, reason: str) -> dict | None:
    """Apunta la negativa `code` de `frozen_id` en la cadena (tanda A del punto 4, A2); su línea.

    `{"event": "refusal", "frozen_id", "code", "reason", "waiting"}`, con su `at` (`band.append`).
    Solo la última de cada `code`: si la última línea de esa congelada ya es una negativa con el
    mismo, nada (no crece en cada llamada). Tampoco si no la escribió `freeze` (ningún evento
    `freeze` de su id: no existe), si está retirada (Inc-12: nada más de ella), ni si la cadena
    misma falla (no cuadra, no sale de sus fotos
    locales, `chain.not_grown` en el git de `repo`, o no se puede escribir): esa negativa ya la dice
    `incubate`, y apuntarla no la arreglaría. Un fallo al apuntarla no tapa la negativa: se calla.
    Con el candado de la congelada (`locked`).

    :returns: la línea apuntada, o None si no se apuntó.
    """
    try:
        if not timestamp.id_freezes(frozen_id, trials.read(root)):
            return None
        read = chain.read(root)
        if read.problems or chain.not_grown(root, repo):
            return None
        recorded = chain.of(frozen_id, read)
        if recorded.retired is not None:
            return None  # retirada: nada más de ella (Inc-12)
        last = recorded.lines[-1].event if recorded.lines else {}
        if last.get("event") == chain.REFUSAL and last.get("code") == code:
            return None
        waiting = chain.REFUSALS.get(code, False)
        event = {"event": chain.REFUSAL, "frozen_id": frozen_id, "code": code, "reason": reason}
        return band.append(event | {"waiting": waiting}, root)
    except (ValueError, OSError):
        return None


def band_command(frozen_id: str) -> str:
    """La banda tras `freeze` (`band_now`): lo que dice, o `SystemExit` con el motivo."""
    try:
        recorded = band_now(frozen_id)
    except ValueError as exc:
        raise SystemExit(said(frozen_id, exc)) from None
    n, skipped = len(recorded.event["windows"]), len(recorded.event["skipped"])
    return (
        f"the band of {frozen_id}: {n} windows ({skipped} skipped at its start). Next, take a "
        "snapshot (scripts/snapshot-registry.sh) and push it with main (`git push origin main "
        f"registro`); then python -m cayiforge.backtest incubate {frozen_id}, in a terminal, "
        "starts its incubation (it asks GitHub: one touch of the key) and follows it"
    )


def band_now(
    frozen_id: str,
    repo: Path | None = None,
    root: Path | None = None,
    now: pd.Timestamp | None = None,
) -> band.Recorded:
    """Calcula (o reanuda) la banda de la congelada `frozen_id`, sin nada más de `incubate`.

    Lo que lanza la línea de comandos tras `freeze` (Inc-8 = a, la forma (ii)): lo de `incubate`
    hasta la banda (`timestamp.require`, `verdict.understood`, `band.same_code`) y la banda
    (`the_band`), con el mismo candado. Ni el evento `start` ni el run: eso lo apunta `incubate`.

    :raises Refused: y lo de `incubate` hasta la banda.
    """
    repo, path = located(frozen_id, repo)
    root = root or trials.location()
    now = now or pd.Timestamp.now(tz="UTC")
    with locked(root, frozen_id):
        not_retired(frozen_id, root)
        _, frozen, rules, start = opened(path, root, repo)
        band.same_code(
            frozen_id,
            rules["reference"]["simulator_sha256"],
            frozen["config"]["strategy"]["path"],
            frozen["strategy_sha256"],
        )
        return the_band(path, repo, root, start, now)


def located(frozen_id: str, repo: Path | None) -> tuple[Path, Path]:
    """El checkout y el .json de la congelada `frozen_id`.

    :raises Refused: si no es un id de congelada, o no está en ese checkout.
    """
    if not trials.ID.fullmatch(frozen_id):
        raise Refused(f"{frozen_id!r} is not the id of a frozen", None)
    repo = repo or store.REPO
    path = repo / trials.FROZEN / f"{frozen_id}.json"
    if not path.is_file():
        raise Refused(f"no {path}: no frozen {frozen_id} in this checkout", None)
    return repo, path


def opened(path: Path, root: Path, repo: Path) -> tuple[bytes, dict, dict, pd.Timestamp]:
    """Lee la congelada `path` para la incubación: sus bytes, su contenido, sus reglas y `start`.

    Y comprueba, en cada llamada, que los intentos anteriores de su prueba siguen siendo los que
    lleva sellados (Inc-10 = a', `attempts.changed`): recalculados con los eventos `freeze`
    anteriores al suyo y la cadena de hoy, tienen que dar la misma lista, y la cabeza de la
    cadena al congelar tiene que seguir en ella. Un intento "sin arrancar" que arranca después,
    o un `void` retocado, la dejan sin incubar.

    Si `timestamp.require` la rechaza con su `start` ya apuntado, su negativa no propone revertir
    y congelar otra vez (`timestamp.AGAIN`): revertirla mataría una incubación que quizá se
    arregla sola (revisor de Inc-10, m-1). Dice que, si no se arregla, se queda sin veredicto
    (`timestamp.STARTED_UNLESS`), o `timestamp.STARTED` donde no proponía nada más.

    :param repo: su checkout, en cuyo git están las fotos del registro y los intentos anteriores.
    :raises SystemExit: si `timestamp.require` la rechaza.
    :raises Refused: si su .json dice otro id, o sus intentos sellados ya no son los de la
        cadena; `verdict.Unjudgeable`, si sus reglas no se saben juzgar.
    """
    try:
        stamps = timestamp.require(path, root)
    except SystemExit as exc:
        if isinstance(exc.code, str) and timestamp.AGAIN in exc.code and has_start(path.stem, root):
            said = exc.code.replace(f"to incubate, {timestamp.AGAIN}", timestamp.STARTED_UNLESS)
            raise SystemExit(said.replace(timestamp.AGAIN, timestamp.STARTED)) from None
        raise
    raw, frozen = band.read_frozen(path)
    rules = frozen["incubation"]
    if frozen["id"] != path.stem:
        raise Refused(f"{path} says it is {frozen['id']}: restore it from git", "frozen_changed")
    verdict.understood(rules)
    if problem := attempts.changed(frozen, trials.read(root).events, root, repo):
        raise Refused(problem, "attempts_changed")
    return raw, frozen, rules, timestamp.first_bar(stamps, frozen["config"]["data"]["bar"])


def retire_command(frozen_id: str, reason: str) -> str:
    """El subcomando `incubate <id> --retire "<motivo>"`: lo que dice, o `SystemExit`."""
    try:
        line = retire(frozen_id, reason)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    return (
        f"{frozen_id} retired at {line['at']}: {line['reason']}\nNothing more is written of it: "
        f"incubate {frozen_id} refuses from now on, and its trial is never frozen again (a retired "
        "frozen counts as abandoned). The line goes to GitHub with the next snapshot and push "
        "(scripts/snapshot-registry.sh; `git push origin main registro`)"
    )


def retire(frozen_id: str, reason: str, repo: Path | None = None, root: Path | None = None) -> dict:
    """Retira la congelada `frozen_id` para siempre, con su motivo.

    Apunta `{"event": "retired", "frozen_id", "reason"}` en la cadena (`band.append`: su `at`, su
    `prev`), que va a la foto y a GitHub como las demás líneas. Es definitiva: después `incubate`
    se niega (`retired`) sin escribir nada más de ella, y para Inc-10 cuenta como abandonada (no
    abre ningún reintento). Retirar no esconde nada: queda escrita, anclada y con su porqué. Para
    la que no puede acabar (`band_late`, `start_invalid`, `attempts_changed`, una atascada en el
    cierre), que `incubate --all` repetiría en cada pasada (revisor de la tanda A, m-4).

    Con el candado de la congelada. No hace falta su .json en este checkout: basta su evento
    `freeze` en el registro (una revertida que no se congeló otra vez también se retira). La que
    sí se congeló otra vez no: el intento nuevo la lleva sellada, y retirarla lo mataría
    (`attempts.successor`; revisor de la tanda B, M-A1).

    :param repo: el checkout en cuyo git están las fotos del registro; por defecto, este.
    :returns: la línea apuntada.
    :raises Refused: sin motivo, si `freeze` no la escribió, si la cadena no cuadra o no tiene la
        forma de lo que escribe `incubate`, si ya está retirada, si es un intento anterior de
        otra congelada de su prueba o si ya tiene su veredicto.
    """
    if not trials.ID.fullmatch(frozen_id):
        raise Refused(f"{frozen_id!r} is not the id of a frozen", None)
    reason = reason.strip()
    if not reason:
        raise Refused(f'retiring {frozen_id} needs its reason, in words: --retire "<why>"', None)
    repo = repo or store.REPO
    root = root or trials.location()
    with locked(root, frozen_id):
        registry = trials.read(root)
        if not timestamp.id_freezes(frozen_id, registry):
            raise Refused(
                f"{frozen_id} has no freeze event in {root / trials.LOG}: freeze did not write "
                "it, so there is nothing to retire",
                None,
            )
        ours = Ours.read(frozen_id, root, repo)
        not_retired(frozen_id, root)
        if (later := attempts.successor(frozen_id, registry.events)) is not None:
            raise Refused(
                f"{frozen_id} is an earlier attempt of {later.get('name')} ({later.get('id')}), "
                "frozen again later, which carries it sealed in its previous_attempts: retired, "
                "it would count as abandoned and that one would refuse for good "
                "(attempts_changed). Nothing to retire: incubate --all no longer lists it",
                None,
            )
        if ours.verdict is not None:
            raise Refused(
                f"{frozen_id} already has its verdict ({ours.verdict.get('verdict')}): there is "
                "nothing to retire",
                None,
            )
        return band.append({"event": chain.RETIRED, "frozen_id": frozen_id, "reason": reason}, root)


def not_retired(frozen_id: str, root: Path) -> None:
    """Se niega si la congelada `frozen_id` está retirada (Inc-12): nada más se escribe de ella.

    Con la cadena rota no dice nada: eso lo dice quien la lee después (`Ours.read`).

    :raises Refused: con el `code` `retired`, si lo está.
    """
    read = chain.read(root)
    if read.problems or (retired := chain.of(frozen_id, read).retired) is None:
        return
    raise Refused(
        f"{frozen_id} was retired at {retired.event.get('at')}: {retired.event.get('reason')}. "
        "Nothing more is written of it, and it is never frozen again",
        "retired",
    )


def has_start(frozen_id: str, root: Path) -> bool:
    """Dice si la cadena de la incubación tiene el `start` de `frozen_id`; si no se lee, que no."""
    try:
        return chain.of(frozen_id, chain.read(root)).start is not None
    except ValueError:
        return False


def incubate_locked(
    path: Path, repo: Path, root: Path, now: pd.Timestamp, remote: str = timestamp.REMOTE
) -> Outcome:
    """`incubate`, ya con el candado de la congelada `path`."""
    not_retired(path.stem, root)
    raw, frozen, rules, start = opened(path, root, repo)
    frozen_id = path.stem
    # Inc-10: una congelada con intentos anteriores lo dice lo primero, como el panel.
    earlier = frozen["previous_attempts"]
    told = [said] if (said := attempts.told(earlier)) else []
    ours = Ours.read(frozen_id, root, repo)
    if ours.verdict is not None:
        if problems := verdict_problems(ours, raw):
            raise Refused(
                f"the verdict recorded for {frozen_id} does not hold: {', '.join(problems)}",
                "verdict_invalid",
            )
        said = [*told, *shown(ours.verdict), *rules_lines(ours.verdict, frozen)]
        return Outcome([], ours.verdict, [*said, "nothing more to do"])
    ref, strategy = rules["reference"], frozen["config"]["strategy"]["path"]
    band.same_code(frozen_id, ref["simulator_sha256"], strategy, frozen["strategy_sha256"])
    end = start + pd.Timedelta(days=rules["days"])
    written: list[dict] = []
    had_band = bool(band.bands_of(frozen_id, root))
    recorded = the_band(path, repo, root, start, now)
    band_line = timestamp.Line(band.LOG, f"the band of {frozen_id}", recorded.line_sha256)
    # Con la banda, el `void` de cada intento sin veredicto: GitHub tiene que llevar ya, en su
    # sitio, la línea que abrió este reintento (Inc-10). Sin toque nuevo: van en la misma pregunta.
    tied = [
        band_line,
        *(
            timestamp.Line(band.LOG, f"the void verdict of {old} (an earlier attempt)", sha256)
            for old, sha256 in attempts.void_lines(earlier)
        ),
    ]
    fields = {
        "frozen_id": frozen_id,
        "frozen_sha256": hashlib.sha256(raw).hexdigest(),
        "band_line_sha256": recorded.line_sha256,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "days": rules["days"],
    }
    # §3: la foto de GitHub lleva también el camino diario de su banda, ya al arrancar y no
    # solo al cerrar (revisor de la tanda A, M-1): si no, uno que la primera foto guardó con otros
    # bytes se vería el día 182, sin arreglo. Sin toque nuevo: va en la misma pregunta.
    days_file = timestamp.Blob(
        f"{band.BAND_DAYS}/{frozen_id}.json",
        f"the daily paths of the band of {frozen_id}",
        recorded.event["days_sha256"],
    )
    if ours.start is None:
        # Inc-2 = b: la pregunta a GitHub, después de la banda (con el toque antes, un push que
        # se retrase se comería el plazo de Inc-8) y antes del `start`, que lleva sus cabezas.
        if not had_band:
            # Recién apuntada: la foto de GitHub no puede llevarla, y el toque se gastaría.
            raise timestamp.NotPushed(
                f"the band of {frozen_id} is recorded, and its incubation starts once GitHub has "
                f"it: {PUSH}\n{timestamp.NOTHING_STARTED} (and GitHub was not asked: its snapshot "
                "cannot have this band yet)"
            )
        heads = timestamp.pushed(path, root, tied, remote=remote, files=[days_file])
        line = band.append(
            {"event": START, **fields, GITHUB: heads.to_dict(), "code": code()}, root
        )
        written.append(line)
        start_sha256, since = line_sha256(line), None
    else:
        start_sha256 = same_start(ours.start, fields)
        since = started_with(frozen_id, ours.start[0])
        held(path, repo, root, since, tied)
    windows = recorded.event["windows"]
    lines = [
        *told,
        f"incubation of {frozen_id}: from {start} to {end} ({rules['days']} days), against a "
        f"band of {len(windows)} windows",
    ]
    catalog = repo / ref["catalog"]
    cfg = incubation_config(frozen, rules, catalog, start, end)
    with reading(catalog, read_dirs(catalog, cfg)) as data:
        reached = reach(catalog, cfg, end)
        last = reached["1m"].last  # el de la cuenta de huecos: su instrumento es el del run
        warnings = [w for w in [chain.stale(last, now, end)] if w]
        archive = catalog.parent / "raw" / "hyperliquid"
        if ours.logs is not None:
            if problem := shrunk(archive, *ours.logs):
                raise Refused(problem, "gaps_shrunk")
        short = [f"{name} {r.said()}" for name, r in reached.items() if r.short]
        try:
            prepared = runner.prepare(cfg, incubation=True)
        except runner.MissingData as exc:
            waiting = not_yet(exc, reached[cfg.data.bar].last, start, last, cfg.data.bar)
            if waiting is None:
                raise Refused(
                    f"the incubation run of {frozen_id} cannot be prepared: {exc}", "run_unprepared"
                ) from exc
            said = waiting[1]
            return Outcome(
                written,
                None,
                [*lines, *notes([*warnings, *late(end, now, short)]), said],
                waiting,
            )
        except ValueError as exc:
            # Unos parámetros que la estrategia rechaza, unas velas torcidas: no es esperar
            # (revisor del paso 4, m-2).
            raise Refused(
                f"the incubation run of {frozen_id} cannot be prepared: "
                f"{type(exc).__name__}: {exc}",
                "run_unprepared",
            ) from exc
        if band.ns(prepared.used.end) != end.value:
            # Las series llegan, pero al run le falta su última barra (revisor del paso 4, B-1).
            short.append(
                f"the run ends at {prepared.used.end}, without its last {cfg.data.bar} bar"
            )
        final = now >= end and not short
        warnings += late(end, now, short)
        bars = whole(prepared, start)
        if bars["count"] < bars["expected"]:
            warnings.append(holed(prepared, start, bars))
        result = runner.simulate(prepared, f"incubation-{frozen_id}", now)
        figures = band.figures(result)
        extra = result.extra_metrics
        seen_run = figures | {k: extra.get(k) for k in RUN_CONTEXT}
        seen_run |= {k: extra[k] for k in STOP_CONTEXT if k in extra}
        days = band.daily(result, start, rules["days"])
        # Lo que queda por simular (las ventanas repetidas, las cifras secundarias) no lo
        # necesita: se suelta, para no sumar su memoria a la de cada run que viene.
        del prepared, result
        if figures["status"] == "liquidated":
            # Las reglas selladas no miran la liquidación; que se vea (revisor del paso 4, m-4).
            warnings.append("the incubation run was liquidated: its figures are after it")
        upto = start if last is None else min(max(last, start), end)
        count, problem, logs = counted(catalog, archive, start, rules, None if final else upto)
        if problem:
            warnings.append(f"the gaps could not be counted: {problem}")
        seen = verdict.Seen(
            total_return=figures["total_return"],
            max_drawdown=figures["max_drawdown"],
            minutes=count.minutes if count else 0,
            gaps=count.gaps if count else None,
            final=final,
        )
        judged = verdict.judge(rules, windows, seen)
        outcome, repeated, refused, closing = judged.outcome, [], None, None
        if outcome is not None:
            # Inc-2 = b: todo veredicto que cierra, también el suspenso temprano, pregunta a
            # GitHub; si no lo confirma, un `check` con el motivo. Antes de repetir las ventanas
            # (revisor del 4b, M-2, opción a): el toque llega tras un run y no tras once, y si
            # GitHub no lo confirma, no se repiten. Lo que pregunta (las líneas de la banda y
            # del `start`, sus cabezas) ya está fijo; las cabezas que apunta el veredicto son
            # las de unos minutos antes de escribirlo.
            start_line = timestamp.Line(band.LOG, f"the start of {frozen_id}", start_sha256)
            try:
                closing = closed(path, root, [band_line, start_line], since, remote, [days_file])
            except timestamp.NotPushed as exc:
                outcome, refused = None, str(exc)
        if final and outcome is not None:
            repeated, changed, refused = rechecked(frozen, catalog, recorded, start_sha256)
            warnings += changed
            if refused:
                # Sin veredicto: un `check` con lo repetido (revisor, m-6); el toque, gastado.
                outcome, closing = None, None
        entered, today, unread = rules_since(frozen, now)
        if unread:
            warnings.append(f"the Hyperliquid rules table cannot be read: {unread}")
        # Solo con el veredicto ya decidido y confirmado: informa, no lo mueve ni lo frena.
        second = secondary(cfg, today, unread, frozen_id, now) if closing is not None else None
        unchanged(path, raw, ref["simulator_sha256"], strategy, frozen["strategy_sha256"])
        event = {
            "event": CHECK if outcome is None else VERDICT,
            "frozen_id": frozen_id,
            "start_line_sha256": start_sha256,
            "band_line_sha256": recorded.line_sha256,
            "now": now.isoformat(),
            "upto": upto.isoformat(),
            "final": final,
            "reach": {name: r.to_dict() for name, r in reached.items()},
            "bars": bars,
            "data": data,
            "run": seen_run,
            # El camino de cada día completo, con la cuenta de la banda (§3): la curva de la
            # página. Informa; la regla sigue con las cifras de `run`.
            band.DAYS: days,
            # N-7 = a: las filas de reglas de Hyperliquid que entraron tras el sello (None si la
            # tabla no se lee). El run de arriba va con las selladas.
            "rules_changed": entered,
            "gaps": dataclasses.asdict(count) if count else {"error": problem},
            **({"logs": logs} if logs else {}),
            "thresholds": judged.thresholds.to_dict(),
            **({"rechecked": repeated} if repeated else {}),
            **({"refused": refused} if refused else {}),
            "warnings": [*warnings, *judged.warnings],
            "code": code(),
        }
        if closing is not None:
            event |= {
                "verdict": judged.outcome,
                "early": judged.early,
                "reasons": list(judged.reasons),
                # Ver-1 = a: las cifras con las reglas de hoy, si no son las selladas. Informan.
                "secondary": second,
                GITHUB: closing.to_dict(),
            }
        line = band.append(event, root)
        written.append(line)
        if refused:
            raise Refused(f"{refused} (recorded as a check in {root / band.LOG})", None)
        # Con la ventana acabada y sin veredicto, es que el catálogo no llega (revisor, m-4).
        waiting = (
            "the catalog does not reach its end yet" if now >= end else "the window has not ended"
        )
        said = (
            [*shown(line), *rules_lines(line, frozen)]
            if outcome
            else [
                *seen_lines(line),
                *rules_lines(line, frozen),
                *notes(event["warnings"]),
                *(f"no verdict yet: {r}" for r in judged.reasons or [waiting]),
            ]
        )
        return Outcome(written, line if outcome else None, [*lines, *said])


@dataclass(frozen=True)
class Ours:
    """Lo que este módulo apuntó de una congelada en `incubation.jsonl`."""

    start: tuple[dict, str] | None  # su evento `start` y el sha256 de su línea
    verdict: dict | None  # su evento `verdict`
    logs: tuple[dict, str] | None  # los registros del último evento que los apuntó, y su `at`

    @classmethod
    def read(cls, frozen_id: str, root: Path, repo: Path) -> "Ours":
        """Lee de la cadena lo apuntado de `frozen_id`, comprobándola entera.

        Que cuadre (`prev`) y que empiece por la de cada foto local del registro
        (`chain.not_grown`, en el git de `repo`): una copia vieja sin el `start` apuntaría otro
        (revisor del 4b, m-3).

        :raises Refused: si la cadena no cuadra o no sale de sus fotos, o lo de esta congelada no
            tiene la forma de lo que escribe `incubate`: un `start` primero, como mucho un
            `verdict`, y nada después.
        """
        read = chain.read(root)
        if read.problems:
            raise Refused(f"{root / band.LOG}: {'; '.join(read.problems)}", None)
        if problem := chain.not_grown(root, repo):
            raise Refused(problem, None)
        recorded = chain.of(frozen_id, read)
        ours = [(line.event, line.sha256) for line in recorded.incubation]
        kinds = recorded.kinds
        if chain.misshapen(kinds) or recorded.misplaced:
            raise Refused(
                f"what {root / band.LOG} has of {frozen_id} ({', '.join(kinds)}) is not what "
                "incubate writes: one start first, and at most one verdict, last; and a retired "
                "line, only as its last one",
                None,
            )
        logs = [(e["logs"], e["at"]) for e, _ in ours if "logs" in e]
        return cls(
            ours[0] if ours else None,
            ours[-1][0] if VERDICT in kinds else None,
            logs[-1] if logs else None,
        )


@contextmanager
def locked(root: Path, frozen_id: str) -> Iterator[None]:
    """Reserva la congelada `frozen_id` para esta llamada; una segunda se niega en vez de esperar.

    Dos a la vez podrían apuntar dos veredictos. El candado (un archivo vacío por congelada) se
    queda: borrarlo sin abrir otra carrera pediría lo de `band.drafting`.
    """
    trials.not_from_a_test()
    folder = root / LOCKS
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"{frozen_id}.lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused(f"another incubate of {frozen_id} is running", None) from None
        yield


def the_band(
    path: Path, repo: Path, root: Path, start: pd.Timestamp, now: pd.Timestamp
) -> band.Recorded:
    """Devuelve la banda comprobada de la congelada `path` (`band.find`); sin ella, la calcula.

    Inc-8 (Cayi, 2026-12-06: "a", la forma (ii)): antes de calcularla apunta su cabecera
    (`band.plan`: la congelada, el código, la lista de ventanas y la huella del catálogo), que ya
    la determina, y el plazo, `start` + `timestamp.BAND_LATE`, se mide sobre el `at` de esa
    cabecera, no sobre el final: un corte a media banda no la mata si el catálogo y el código no
    cambiaron, y la siguiente llamada la reanuda (revisor del paso 4, M-1). Una cabecera nueva,
    solo si la última ya no casa (un `--pull` entre medias) y aún en plazo. La banda apuntada
    tiene que casar con la última cabecera anterior a ella, apuntada en plazo. La cabecera lleva
    también `start` y `deadline` (tanda A del punto 4, A2b): `chain.band_state` los lee de ahí, y
    el plazo que vale es el de la primera (`deadline_of`).

    :raises Refused: si es tarde o la banda no es la de su cabecera, y lo que lance `band`
        (`band.Refused`).
    """
    frozen_id, deadline = path.stem, deadline_of(path.stem, root, start)
    if not band.bands_of(frozen_id, root):
        header = band.plan(path, repo, root).header
        pledges = pledged(frozen_id, root)
        differ = band.unlike(header, pledges[-1]) if pledges else []
        pledge = pledges[-1] if pledges and not differ else None
        if pledge is None:
            if now > deadline:
                raise Refused(
                    too_late(frozen_id, root, start, deadline, now, pledges, differ), "band_late"
                )
            # A2b: con su `start` y su plazo, para que el panel los lea sin los sellos.
            when = {"start": start.isoformat(), "deadline": deadline.isoformat()}
            pledge = band.append({"event": HEADER, **header, **when}, root)
        on_time(frozen_id, pledge, deadline)
        print(
            f"computing the band of {frozen_id}, pledged at {pledge['at']}: an hour or two. If it "
            f"is cut short, run `incubate {frozen_id}` again to resume it",
            file=sys.stderr,
        )
        band.compute(path, repo, root, pledged=pledge)
    recorded = band.find(path, repo, root)
    pledges = pledged(frozen_id, root, before=recorded.line_sha256)
    if not pledges:
        raise Refused(
            f"the band of {frozen_id} has no header recorded before it: it was not pledged",
            "band_invalid",
        )
    on_time(frozen_id, pledges[-1], deadline)
    try:
        differ = band.unlike(band.header_of(recorded.event), pledges[-1])
    except KeyError as exc:
        raise Refused(f"the band of {frozen_id} is malformed (no {exc})", "band_invalid") from exc
    if differ:
        raise Refused(
            f"the band of {frozen_id} is not the one pledged at {pledges[-1]['at']} "
            f"({', '.join(differ)} differ)",
            "band_invalid",
        )
    return recorded


def deadline_of(frozen_id: str, root: Path, start: pd.Timestamp) -> pd.Timestamp:
    """El plazo de Inc-8 de la banda de `frozen_id`: el `deadline` de su primera cabecera.

    Lo dicho antes es lo que vale (revisor de la tanda A, s-2): si `timestamp.BAND_LATE` cambia
    con una cabecera ya apuntada, `incubate` y `chain.band_state` siguen diciendo lo mismo. Sin
    ninguna cabecera que lo lleve, `start` + `timestamp.BAND_LATE`, el de hoy.

    :raises Refused: si la cadena no cuadra (`pledged`), o la cabecera lleva un plazo que no se
        lee como una hora UTC.
    """
    for pledge in pledged(frozen_id, root):
        said = pledge.get("deadline")
        if not isinstance(said, str):
            continue
        try:
            deadline = pd.Timestamp(said)
        except ValueError:
            deadline = None
        if deadline is None or deadline.tzinfo is None:
            raise Refused(
                f"the header of the band of {frozen_id} at {pledge.get('at')} has a deadline "
                f"that does not read as a UTC time ({said!r}): it was edited by hand",
                "band_invalid",
            )
        return deadline
    return start + timestamp.BAND_LATE


def pledged(frozen_id: str, root: Path, before: str | None = None) -> list[dict]:
    """Las cabeceras de banda apuntadas de `frozen_id`, en orden.

    :param before: el sha256 de una línea de la cadena (la de su banda): solo las de antes.
    :raises Refused: si la cadena no cuadra.
    """
    read = chain.read(root)
    if read.problems:
        raise Refused(f"{root / band.LOG}: {'; '.join(read.problems)}", None)
    out = []
    for event, sha256 in zip(read.events, read.hashes, strict=True):
        if sha256 == before:
            break
        if event.get("event") == HEADER and event.get("frozen_id") == frozen_id:
            out.append(event)
    return out


def on_time(frozen_id: str, pledge: dict, deadline: pd.Timestamp) -> None:
    """Se niega si la cabecera `pledge` se apuntó después del plazo de Inc-8, `deadline`."""
    at = pd.Timestamp(pledge["at"])
    if at > deadline:
        raise Refused(
            f"the band of {frozen_id} was pledged at {at:%Y-%m-%d %H:%M} UTC, after its deadline, "
            f"{deadline:%Y-%m-%d %H:%M} UTC: the "
            f"market of its incubation could have weighed on it. To incubate it, {timestamp.AGAIN}",
            "band_late",
        )


def too_late(
    frozen_id: str,
    root: Path,
    start: pd.Timestamp,
    deadline: pd.Timestamp,
    now: pd.Timestamp,
    pledges: list[dict],
    differ: list[str],
) -> str:
    """El motivo, cuando la banda de `frozen_id` ya no se puede empezar (Inc-8), y cómo seguir.

    Las dos órdenes para congelar otra vez su run salen de su evento `freeze`. Si tenía una
    cabecera, dice qué campos suyos (`differ`) ya no son los de hoy; si solo es `band_sha256`
    (un commit que tocó band.py), la banda aún se reanuda desde un checkout con el band.py de
    entonces (revisor del corrector del paso 4, m-5).
    """
    when = f"{chain.hours(deadline - start)} h after its start, {start:%Y-%m-%d %H:%M} UTC"
    events = timestamp.id_freezes(frozen_id, trials.read(root))
    if len(events) == 1 and all(isinstance(events[0].get(k), str) for k in FREEZE_FIELDS):
        e = events[0]
        how = (
            "Nothing is lost but the days. Freeze the same run again, with a new id and a later "
            f"start:\n  git revert --no-edit {e['commit'][:12]}\n"
            f"  python -m cayiforge.backtest freeze {e['run_id']} --name {e['name']}"
        )
    else:
        how = f"To incubate it, {timestamp.AGAIN}"
    cut = ""
    if pledges:
        started = f" Its band was started at {pd.Timestamp(pledges[-1]['at']):%Y-%m-%d %H:%M} UTC"
        if differ == ["band_sha256"]:
            cut = (
                f"{started}, and since then only band.py changed (band_sha256 differs): it can "
                f"still be resumed from a checkout whose band.py is the one of then (git log -- "
                f"src/cayiforge/backtest/band.py), with incubate {frozen_id} there."
            )
        else:
            pulled = " (a --pull?)" if set(differ) & PULLED else ""
            cut = (
                f"{started}, but {', '.join(differ)} differ since{pulled}, so it cannot be resumed."
            )
    return (
        f"{frozen_id} cannot incubate: its band had to be started by {deadline:%Y-%m-%d %H:%M} "
        f"UTC ({when}), and it is {now:%Y-%m-%d %H:%M} UTC, {chain.hours(now - deadline)} h too "
        f"late.{cut}\nIt has no band, and none is computed now: the market of its incubation is "
        f"already in sight.\n{how}"
    )


def started_with(frozen_id: str, start: dict) -> timestamp.Heads:
    """Las cabezas de GitHub que apuntó el `start` de `frozen_id`: con ellas se cierra (C).

    :raises Refused: si no las lleva como las escribe `incubate`: dos sha de commit.
    """
    recorded = start.get(GITHUB)
    main, registro = (
        recorded.get(branch) if isinstance(recorded, dict) else None
        for branch in (timestamp.MAIN, timestamp.REGISTRY)
    )
    if (
        not isinstance(main, str)
        or not isinstance(registro, str)
        or not trials.COMMIT.fullmatch(main)
        or not trials.COMMIT.fullmatch(registro)
    ):
        raise Refused(
            f"the start recorded for {frozen_id} does not say the heads of GitHub it started "
            f"with (`{GITHUB}`): incubate always records them, so it was appended or edited by "
            f"hand. Find out which before trusting anything: {timestamp.STARTED}",
            "start_invalid",
        )
    return timestamp.Heads(main, registro)


def held(
    path: Path, repo: Path, root: Path, since: timestamp.Heads, lines: list[timestamp.Line]
) -> None:
    """Comprueba en local que las cabezas del `start` (`since`) atan la congelada `path`.

    Lo de A y B de `timestamp.pushed` con ellas, sin preguntar a GitHub ni gastar un toque
    (`timestamp.untied`): el commit de su `freeze` en ese `main` y sin retoques hasta él, y la
    foto de ese `registro` con su evento `freeze` y las líneas `lines`: la de su banda y, si es
    un reintento, la del `void` de cada intento sin veredicto (Inc-10). `incubate` solo apunta
    un `start` con unas cabezas que GitHub acaba de dar y que cumplen eso, y como las ramas solo
    avanzan, se sigue cumpliendo. Sin esto, un `start` escrito a mano con unas cabezas viejas (de
    antes de subir la banda) arrancaría sin preguntar y dejaría C sin efecto (revisor del 4b,
    M-1).

    Lo que mide es eso, en el git local: no que GitHub haya tenido esas cabezas. Si este clon
    sabe lo que vio de GitHub en su último push o fetch (`timestamp.tracked`, `origin/main` y
    `origin/registro`), las del `start` tienen que estar en ellas: unas cabezas locales que
    nunca se subieron no pasan (revisor de Inc-10, m-2). Sin `origin/*`, como antes: el
    veredicto pregunta a GitHub de todas formas.

    :param repo: el checkout de la congelada, con sus `origin/*`.
    :raises Refused: si no lo cumplen.
    """
    if problem := timestamp.untied(path, root, since, lines):
        raise Refused(
            f"the start recorded for {path.stem} is not tied to GitHub: checked here, without "
            f"asking it, against the heads it records (main {since.main[:12]}, registro "
            f"{since.registro[:12]}), {problem.why}. incubate records a start only with heads "
            "where its freeze and its band already are, so this one was appended or edited by "
            "hand, or something here was restored from an older copy. Find out which before "
            f"trusting anything: {timestamp.STARTED}",
            "start_invalid",
        )
    seen = timestamp.tracked(repo)
    if seen is None:
        return
    behind = [
        f"its {branch} {old[:12]} is not in origin/{branch} ({new[:12]})"
        for (branch, old), new in zip(since.to_dict().items(), seen.to_dict().values(), strict=True)
        if trials.git_bytes(repo, "merge-base", "--is-ancestor", old, new) is None
    ]
    if behind:
        raise Refused(
            f"the start recorded for {path.stem} records heads that this clone never saw on "
            f"GitHub ({'; '.join(behind)}, as its last push or fetch left them). If this clone "
            "is behind GitHub, `git fetch origin` and run it again; if not, that start was "
            "appended or edited by hand with heads that were never pushed: find out which "
            "before trusting anything",
            "start_invalid",
        )


def closed(
    path: Path,
    root: Path,
    lines: list[timestamp.Line],
    since: timestamp.Heads | None,
    remote: str,
    files: list[timestamp.Blob] | None = None,
) -> timestamp.Heads:
    """Pregunta a GitHub antes de escribir el veredicto de la congelada `path`; da sus cabezas.

    Lo de `timestamp.pushed` con las cabezas del arranque (`since`): A, B y C, y que la foto de
    GitHub lleva ya la línea de la banda y la del `start` (`lines`), las de la cadena local
    (Inc-11b = a: así la semilla de las ventanas repetidas no se vuelve a tirar), y los archivos
    `files` con su sha256: el camino diario de su banda (§3), que así tiene copia antes de cerrar.

    :param since: las del `start`; None si se apuntó en esta misma llamada, y entonces no se
        pregunta: la foto de GitHub no puede llevarlo, y el toque se gastaría.
    :raises timestamp.NotPushed: si GitHub no lo confirma, o no se le pudo preguntar.
    """
    if since is None:
        raise timestamp.NotPushed(
            f"the start of {path.stem} was recorded in this same call, and its verdict is "
            f"written once GitHub has it: {PUSH}\n{timestamp.NO_VERDICT} (and GitHub was not "
            "asked: its snapshot cannot have this start yet)"
        )
    return timestamp.pushed(path, root, lines, since, remote, files or [])


def verdict_problems(ours: "Ours", raw: bytes) -> list[str]:
    """Dice qué no casa del veredicto apuntado con su `start` y con este .json (`raw`).

    Que lleve el sha256 de la línea de su `start`, que ese `start` sea de estos bytes y que su
    banda sea la del `start`. Sin esto, un `verdict` añadido a mano se enseñaría sin más (revisor
    del paso 4, m-1); la cadena sin ancla, en "Lo que no cubre".
    """
    assert ours.verdict is not None and ours.start is not None  # `Ours.read`: un `start` primero
    (start, start_sha256), judged = ours.start, ours.verdict
    return [
        what
        for what, wrong in (
            ("not the line of its start", judged.get("start_line_sha256") != start_sha256),
            (
                "its start is of another .json",
                start.get("frozen_sha256") != hashlib.sha256(raw).hexdigest(),
            ),
            (
                "another band than its start",
                judged.get("band_line_sha256") != start.get("band_line_sha256"),
            ),
        )
        if wrong
    ]


def sample(seed: str, n: int, k: int) -> list[int]:
    """Elige `k` de los índices `0..n-1` (todos, si son menos) con la semilla `seed`, en orden.

    Cada índice, por el sha256 de la semilla y él: la misma semilla da siempre los mismos, en
    cualquier versión de Python (`random` podría cambiar su algoritmo).
    """
    order = sorted(range(n), key=lambda i: hashlib.sha256(f"{seed}:{i}".encode()).hexdigest())
    return sorted(order[:k])


def rechecked(
    frozen: dict, catalog: Path, recorded: band.Recorded, seed: str
) -> tuple[list[dict], list[str], str | None]:
    """Repite unas pocas ventanas de la banda antes del veredicto final (Inc-11 = a).

    `RECHECKED` ventanas, elegidas por `seed`, el sha256 de la línea del `start`: quien lanza
    `incubate` no las elige, y son las mismas en cada llamada. Cada una, con `band.measure`,
    como la calculó la banda. Si lee los mismos datos (su `data_read_sha256`) y da otras cifras,
    la banda no es lo que calcula este código (retocada a mano, o un simulador que no repite):
    se niega. Si lee otros datos (Binance corrigió su catálogo después: `corrections.py`,
    `republished.py`), o ya no se puede preparar, solo avisa, y el veredicto sigue: una
    corrección no se distingue de una trampa, y negarse dejaría sin veredicto a una sana.

    Al negarse, para en esa ventana; `incubate` apunta lo repetido hasta ella en un `check`, con
    el motivo, para que quede rastro (revisor del corrector del paso 4, m-6).

    :returns: lo repetido de cada ventana (va en el evento), los avisos y, si se niega, el motivo
        (con las cifras de la banda y las de ahora): con los mismos datos y otras cifras, o si una
        ventana falla de otro modo.
    """
    windows = recorded.event["windows"]
    asked = band.reference_config(frozen, catalog)
    out, warnings = [], []
    for k in sample(seed, len(windows), RECHECKED):
        w = windows[k]
        span = band.Window(pd.Timestamp(w["start"]), pd.Timestamp(w["end"]))
        where = f"window {k} of the band ({w['start']} -> {w['end']})"
        try:
            row = band.measure(band.window_config(asked, span), f"recheck-{frozen['id']}-{k}")
        except band.MissingData as exc:
            out.append({"k": k, "start": w["start"], "same_data": False, "error": str(exc)})
            warnings.append(
                f"{where} cannot be repeated ({exc}): its data changed since the band (a "
                "correction of Binance?)"
            )
            continue
        except Exception as exc:  # cualquiera: sin repetirla, no hay veredicto final aún
            error = f"{type(exc).__name__}: {exc}"
            out.append({"k": k, "start": w["start"], "error": error})
            # Repetir solo sirve si falló por algo pasajero (memoria, disco).
            again = (
                "Run it again"
                if isinstance(exc, OSError | MemoryError)
                else "It will most likely fail the same way: fix its cause before running it again"
            )
            return out, warnings, f"{where} could not be repeated ({error}), so no verdict. {again}"
        same_data = row["data_read_sha256"] == w["data_read_sha256"]
        # El camino de cada día no va en la línea de la banda: no se compara aquí.
        repeated = json.loads(json.dumps({m: v for m, v in row.items() if m != band.DAYS}))
        differ = {m: {"band": w.get(m), "now": v} for m, v in repeated.items() if w.get(m) != v}
        if same_data and differ:
            out.append({"k": k, "start": w["start"], "same_data": True, "differ": differ})
            told = "; ".join(
                f"{m} {d['band']!r} in the band, {d['now']!r} now" for m, d in differ.items()
            )
            refused = (
                f"{where}, repeated on the same data, gives other figures ({told}): the band is "
                "not what this code computes (edited by hand, or a simulator that does not "
                "repeat itself). No verdict"
            )
            return out, warnings, refused
        if not same_data:
            warnings.append(
                f"{where} reads other data than when the band was computed (a correction of "
                "Binance?): its figures are not compared"
            )
        out.append({"k": k, "start": w["start"], "same_data": same_data, "same": not differ})
    return out, warnings, None


def not_yet(
    exc: runner.MissingData,
    strategy_last: pd.Timestamp | None,
    start: pd.Timestamp,
    last_minute: pd.Timestamp | None,
    bar: str,
) -> tuple[str, str] | None:
    """Dice si al run solo le falta lo que aún no ha llegado: su `code` y lo que se escribe, o None.

    Lo que falta de antes de `start` (`before_start`: el grid sin sus `range_days` enteros) es
    esperar solo mientras la serie de la estrategia no llega a la barra que cierra en `start`
    menos un intervalo: esa cierra después del sello, así que al congelar nunca está, y la trae
    el `--pull` siguiente (revisor del corrector del paso 4, M-1). Si ya llega, esperar no lo
    arregla: se niega desde la primera llamada (revisor de Inc-9 e Inc-7, M-3). Lo que falta de
    después, solo mientras no hay ninguna barra de la estrategia que cierre en `start` o
    después. Lo demás no es esperar (revisor del paso 4, m-2).

    :param strategy_last: el cierre de la última barra de la estrategia en el catálogo.
    :param last_minute: el de la última vela de 1m.
    :param bar: el intervalo de la estrategia ("1h"…).
    """
    if exc.before_start:
        if strategy_last is not None and strategy_last >= start - INTERVALS[bar].delta:
            return None
        return "not_pulled", f"nothing recorded up to its start yet: --pull ({exc})"
    if strategy_last is not None and strategy_last >= start:
        return None
    if last_minute is None or last_minute <= start:
        return "nothing_recorded", "nothing recorded after its start yet"
    return "nothing_to_judge", f"nothing to judge yet: {exc}"


def same_start(start: tuple[dict, str], fields: dict) -> str:
    """Comprueba que el `start` apuntado es el de hoy; devuelve el sha256 de su línea.

    :raises Refused: si algo no casa (otra congelada en sus bytes, otra banda, otras fechas).
    """
    event, sha256 = start
    differ = [k for k, v in fields.items() if event.get(k) != v]
    if differ:
        raise Refused(
            f"the start recorded for {fields['frozen_id']} is not this one ({', '.join(differ)} "
            f"differ): {', '.join(f'{k} {event.get(k)!r}' for k in differ)}",
            "start_invalid",
        )
    return sha256


def line_sha256(line: dict) -> str:
    """El sha256 de una línea que acaba de escribir `band.append`, como lo calcula `trials.read`."""
    return hashlib.sha256(json.dumps(line, ensure_ascii=False).encode()).hexdigest()


def code() -> dict[str, str]:
    """El sha256 del código de lo que cuenta y juzga, fuera del hash del simulador (forense).

    No se compara: un arreglo a mitad de una incubación la mataría. Queda en cada evento.
    """
    modules = {
        "incubate": sys.modules[__name__],
        "verdict": verdict,
        "gaps": gaps,
        "band": band,
        "chain": chain,
        "attempts": attempts,
    }
    return {name: trials.code_sha256(Path(inspect.getfile(m))) for name, m in modules.items()}


@dataclass(frozen=True)
class Reach:
    """Hasta dónde llega una serie del catálogo, y hasta dónde tiene que llegar para el final."""

    last: pd.Timestamp | None  # el cierre de su última barra, o su último pago; None sin ninguno
    needed: pd.Timestamp

    @property
    def short(self) -> bool:
        """Si no llega a donde tiene que llegar."""
        return self.last is None or self.last < self.needed

    def said(self) -> str:
        """Hasta dónde llega, frente a lo que necesita, como se escribe."""
        return f"reaches {self.last or 'nothing'}, and needs {self.needed}"

    def to_dict(self) -> dict[str, str | None]:
        """Como va en el evento."""
        return {
            "last": None if self.last is None else self.last.isoformat(),
            "needed": self.needed.isoformat(),
        }


def reach(catalog: Path, cfg: RunConfig, end: pd.Timestamp) -> dict[str, Reach]:
    """Dice hasta dónde llega cada serie que leen el run de la incubación y la cuenta de huecos.

    Un `--pull` las escribe una a una (1m la primera, el funding al final; data/ingest.py): uno
    cortado deja el 1m en `end` y las demás atrás, y un veredicto final con ellas se escribiría
    para siempre sobre un run más corto o sin funding (revisor del paso 4, B-1). Las barras, por
    el cierre de la última:

    - las de 1m, en `end`: la cuenta de huecos, los minutos que abren en `[start, end)`;
    - las de la estrategia, las de ejecución y las de la escalera que ejecuta sus huecos
      (`runner.fill_gaps`: los intervalos entre los dos), en la última barra de la ventana, la
      que cierra en `end` menos un intervalo de la estrategia;
    - el funding de Hyperliquid, con un pago en la última hora de la ventana o después.

    :returns: por intervalo ("1m", "1h"…) y `FUNDING`, lo que hay y lo que hace falta.
    """
    instrument, strategy = cfg.data.instrument, INTERVALS[cfg.data.bar].delta
    out = {
        name: Reach(last_close(catalog, instrument, name), end - strategy) for name in ladder(cfg)
    }
    out["1m"] = Reach(last_close(catalog, instrument, "1m"), end)
    out[FUNDING] = Reach(
        last_payment(catalog, cfg.venue.funding_instrument), end - pd.Timedelta(hours=1)
    )
    return out


def ladder(cfg: RunConfig) -> list[str]:
    """Los intervalos de las barras que ejecutan el run: de las de ejecución a las de la estrategia.

    Los de en medio, los de la escalera con que el modo de incubación ejecuta los huecos
    (`runner.fill_gaps`).
    """
    strategy = INTERVALS[cfg.data.bar].delta
    execution = INTERVALS[cfg.data.execution_bar].delta
    return [i.name for i in INTERVALS.values() if execution <= i.delta <= strategy]


def read_dirs(catalog: Path, cfg: RunConfig) -> list[Path]:
    """Los directorios del catálogo que leen el run de la incubación y la cuenta de huecos.

    Los de una ventana de la banda (`band.series_dirs`), las barras de toda la escalera
    (`ladder`) y las de 1m, con que se cuentan los huecos.
    """
    bars = {
        catalog / "data" / "bar" / str(bar_type(cfg.data.instrument, INTERVALS[name]))
        for name in [*ladder(cfg), "1m"]
    }
    return sorted(set(band.series_dirs(catalog, cfg)) | bars)


@contextmanager
def reading(catalog: Path, dirs: list[Path]) -> Iterator[list[dict]]:
    """Reserva el catálogo para leerlo mientras duran el run y la cuenta; da su huella.

    El candado del catálogo (`band.reading`, el de `locked`), compartido y sin esperar: si una
    ingesta o una reconstrucción lo tienen, se niega en vez de leer una serie vieja y otra nueva,
    o ninguna en el instante en que `finish` cambia el `.new` por la serie, y contarlo todo como
    hueco (revisor del paso 4, M-3). Mientras lo tiene, la que empiece se niega ella. Con un
    `.new` pendiente (una escritura cortada, que termina la siguiente ingesta), también se niega.
    La huella (`band.catalog_print` de `dirs`) va en el evento: el rastro de lo que leyó.

    :raises band.Refused: si el catálogo se está escribiendo.
    :raises Refused: si tiene una escritura a medias.
    """
    with band.reading(catalog):
        seen = band.catalog_print(catalog, dirs)
        if pending := [x["path"] for x in seen if x["path"].endswith(band.PENDING)]:
            raise Refused(
                f"a write to the catalog is unfinished ({', '.join(pending)}): let the next "
                "ingest finish it, then run it again",
                "catalog_unfinished",
            )
        yield seen


def last_close(catalog: Path, instrument: str, bar: str) -> pd.Timestamp | None:
    """El cierre de la última barra `bar` de `instrument` en el catálogo; None si no hay."""
    try:
        _, end = band.catalog_span(catalog, instrument, bar)
    except band.Refused:
        return None
    return end - INTERVALS[bar].delta


def last_payment(catalog: Path, identifier: str) -> pd.Timestamp | None:
    """La hora (`ts_event`) del último pago de funding de `identifier`; None sin ninguno."""
    files = sorted((catalog / "data" / "funding_rate_update" / identifier).glob("*.parquet"))
    if not files:
        return None
    ts = ds.dataset(files, format="parquet").to_table(columns=["ts_event"]).column("ts_event")
    return pd.Timestamp(int(ts.to_numpy().astype("int64").max()), tz="UTC") if len(ts) else None


def whole(prepared: runner.Prepared, start: pd.Timestamp) -> dict[str, int]:
    """Cuántas barras de la estrategia tiene el run, y cuántas cierran de `start` a su última.

    `reach` solo mira la última barra de cada serie; esto, las de dentro (revisor del corrector
    del paso 4, m-1).
    """
    interval = INTERVALS[prepared.used.bar].delta.value
    expected = (band.ns(prepared.used.end) - start.value) // interval
    return {"count": len(prepared.bars), "expected": expected}


def holed(prepared: runner.Prepared, start: pd.Timestamp, bars: dict[str, int]) -> str:
    """El aviso de un run al que le faltan barras de la estrategia dentro (`whole`).

    Avisa y no niega (decidido por el coordinador, 2026-12-11): un agujero real del exchange no
    se llena nunca y dejaría a la congelada sin veredicto para siempre; los huecos del 1m ya
    tienen su regla sellada.
    """
    first = pd.Timestamp(band.ns(prepared.used.start), tz="UTC")
    late_first = "" if first == start else f", the first at {first}"
    return (
        f"the incubation run has {bars['count']} of the {bars['expected']} {prepared.used.bar} "
        f"bars that close from {start} to its last{late_first}: it runs without the missing ones"
    )


def late(end: pd.Timestamp, now: pd.Timestamp, short: list[str]) -> list[str]:
    """Con la ventana acabada y alguna serie corta, el aviso de que falta el `--pull`."""
    if now < end or not short:
        return []
    return [
        f"the window ended at {end}, and the catalog does not reach it yet ({'; '.join(short)})"
        ": --pull and run it again for its verdict"
    ]


def shrunk(archive: Path, logs: dict, at: str) -> str | None:
    """Dice qué registro de huecos ya no empieza por lo que tenía al apuntarse en `at`, si alguno.

    Solo se añade a ellos (`ledger.append`), así que lo de antes sigue al principio. Uno que
    encoge o se reescribe cambiaría la cuenta sin que el sha256 de hoy lo dijera (revisor del
    paso 2, m-4).
    """
    for name, before in logs.items():
        log = archive / name
        try:
            data = log.read_bytes()
        except FileNotFoundError:
            data = b""  # vacío entonces, sigue valiendo; sin él, la cuenta dirá que no puede
        except OSError as exc:
            return f"cannot read {log} ({exc}), which had {before['bytes']} bytes at {at}"
        if hashlib.sha256(data[: before["bytes"]]).hexdigest() != before["sha256"]:
            return (
                f"{log} no longer starts with the {before['bytes']} bytes it had at {at}: it "
                "shrank or was rewritten, and the gaps would be counted against another history. "
                "Restore it from its copy and run it again"
            )
    return None


def counted(
    catalog: Path, archive: Path, start: pd.Timestamp, rules: dict, until: pd.Timestamp | None
) -> tuple[gaps.Count | None, str | None, dict | None]:
    """Cuenta los huecos con la regla sellada (`gaps.count`), sin dejar que un fallo dé 0.

    :returns: la cuenta y los registros con que se hizo (tamaño y sha256 de cada uno), o el
        motivo por el que no se pudo contar: cualquier excepción, o un registro que cambió
        mientras.
    """
    before = printed(archive)
    try:
        count = gaps.count(catalog, start, rules["days"], rules["gaps"], until)
    except Exception as exc:  # cualquiera: nunca se lee como 0 huecos (revisor del paso 2, m-4)
        return None, f"{type(exc).__name__}: {exc}", None
    after = printed(archive)
    if (
        before is None
        or after is None
        or after != before
        or any(after[n]["sha256"] != count.read[n] for n in LOGS)
    ):
        return None, "a record changed while the gaps were counted", None
    return count, None, after


def printed(archive: Path) -> dict | None:
    """El tamaño y el sha256 de cada registro de huecos; None si alguno no se lee."""
    out = {}
    for name in LOGS:
        try:
            data = (archive / name).read_bytes()
        except OSError:
            return None
        out[name] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    return out


def incubation_config(
    frozen: dict, rules: dict, catalog: Path, start: pd.Timestamp, end: pd.Timestamp
) -> RunConfig:
    """La config del run de la incubación: la pedida de la congelada, sobre lo grabado.

    El instrumento de la incubación, el catálogo de su `reference` (el de verdad: `freeze` no
    congela con otro) y las barras de la estrategia con cierre en `[start, end)`, como cada
    ventana de la banda (Inc-3).
    """
    asked = config.from_dict(frozen["config"])
    data = dataclasses.replace(
        asked.data,
        instrument=rules["instrument"],
        catalog=str(catalog),
        start=start.isoformat(),
        end=end.isoformat(),
    )
    return dataclasses.replace(asked, data=data)


def rules_since(
    frozen: dict, now: pd.Timestamp
) -> tuple[list[dict] | None, dict | None, str | None]:
    """Mira qué reglas de Hyperliquid cambiaron desde que se selló la congelada (N-7 = a).

    :returns: las filas de la tabla que entraron tras el sello (`hl_rules.entered`: `[]` si
        ninguna), la que rige el día de `now` y None; o, si la tabla no se lee, None, None y por
        qué. No se niega: la incubación va con las reglas selladas, no con la tabla.
    """
    sealed = trials.config_rules(frozen["config"])
    sealed_day = pd.Timestamp(frozen["frozen_at"]).tz_convert("UTC").date()
    day = now.tz_convert("UTC").date()
    try:
        table = hl_rules.rows()
        return hl_rules.entered(sealed, sealed_day, day, table), hl_rules.current(day, table), None
    except ValueError as exc:
        return None, None, str(exc)


def secondary(
    cfg: RunConfig, today: dict | None, unread: str | None, frozen_id: str, now: pd.Timestamp
) -> dict | None:
    """Calcula las cifras secundarias del veredicto: la misma ventana, con las reglas de hoy.

    Ver-1 = a: si Hyperliquid cambió una regla desde el sello, el veredicto que
    manda es el de las reglas selladas, y estas cifras solo informan (para decidir el paso a
    live). Va sellado así en `incubation.verdicts`. No se comparan con la banda, que es de las
    reglas selladas, así que no llevan veredicto. Como la banda, no es una prueba: no pasa por
    `runner.run`.

    Nunca tumba el veredicto principal: si no se puede simular (la fila de hoy no admite el
    apalancamiento de la congelada, p. ej.), lleva el motivo en `error`.

    :param cfg: la config del run de la incubación, con las reglas selladas.
    :param today: la fila que rige hoy (`rules_since`); None si la tabla no se lee, por `unread`.
    :returns: None si las reglas de hoy son las selladas; si no, `{"rules", "total_return",
        "max_drawdown", "status"}`, con `status` el del run (`ok` o `liquidated`), o `{"rules",
        "error"}`.
    """
    if today is None:
        return {"rules": None, "error": f"the Hyperliquid rules table cannot be read: {unread}"}
    if hl_rules.compare(dataclasses.asdict(cfg.rules), today) == hl_rules.SAME:
        return None
    try:
        again = dataclasses.replace(cfg, rules=config.Rules(**hl_rules.values(today)))
        prepared = runner.prepare(again, incubation=True)
        figures = band.figures(runner.simulate(prepared, f"incubation-secondary-{frozen_id}", now))
    except Exception as exc:  # cualquiera: informa, y el veredicto principal no espera por ella
        return {"rules": today, "error": f"{type(exc).__name__}: {exc}"}
    return {"rules": today} | {k: figures[k] for k in ("total_return", "max_drawdown", "status")}


def rules_lines(event: dict, frozen: dict) -> list[str]:
    """Lo que un `check` o un `verdict` apuntó de las reglas de Hyperliquid, como se escribe.

    Una línea por fila que entró tras el sello, con lo que cambió respecto a la anterior
    (`hl_rules.changes`), y otra con las cifras secundarias, si las hay. Nada si nada cambió.
    """
    lines, before = [], trials.config_rules(frozen["config"])
    for row in event.get("rules_changed") or []:
        told = ", ".join(
            f"{c['field']} {c['from']!r} -> {c['to']!r}" for c in hl_rules.changes(before, row)
        )
        lines.append(
            f"Hyperliquid changed its rules on {row['since']} ({told or 'no value differs'}; "
            f"{row['source']}): it goes on with the sealed ones"
        )
        before = row
    second = event.get("secondary")
    if second:
        lines.append(
            "with the rules of today (secondary, it does not judge): "
            + (
                f"no figures ({second['error']})"
                if "error" in second
                else f"total_return {second['total_return']:.4%}, max_drawdown "
                f"{second['max_drawdown']:.4%}"
                f"{' (liquidated)' if second['status'] == 'liquidated' else ''}"
            )
        )
    return lines


def unchanged(path: Path, raw: bytes, simulator: str, strategy: str, strategy_sha256: str) -> None:
    """Se niega si la congelada, el simulador o la estrategia cambiaron durante el run.

    :raises Refused: si alguno cambió en disco.
    """
    if path.read_bytes() != raw:
        raise Refused(
            f"{path} changed during the incubation run: nothing recorded", "frozen_changed"
        )
    changed = trials.code_changed(strategy, strategy_sha256)
    if changed or trials.simulator_sha256() != simulator:
        raise Refused(
            f"the {changed or 'simulator'} changed during the incubation run: nothing recorded",
            "strategy_changed" if changed else "simulator_changed",
        )


def notes(warnings: list[str]) -> list[str]:
    """Los avisos, como se escriben."""
    return [f"warning: {w}" for w in warnings]


def seen_lines(event: dict) -> list[str]:
    """Lo visto que apuntó un evento `check` o `verdict`, como se escribe."""
    run, g, t = event["run"], event["gaps"], event["thresholds"]
    gaps_text = (
        f"gaps not counted ({g['error']})"
        if "error" in g
        else f"{g['gaps']} gap minutes in the {g['minutes']} counted"
    )
    liquidated = " (liquidated)" if run.get("status") == "liquidated" else ""
    return [
        f"seen up to {run['used']['end']}{liquidated}: total_return {run['total_return']:.4%} (p5 "
        f"{t['total_return_p5']:.4%}, p95 {t['total_return_p95']:.4%}), max_drawdown "
        f"{run['max_drawdown']:.4%} (p95 {-t['drawdown_depth_p95']:.4%}); {gaps_text}",
        *(w["text"] for w in runner.stop_warnings(run)),
    ]


def shown(event: dict) -> list[str]:
    """El veredicto apuntado, como se escribe.

    :raises Refused: si le falta algo de lo que escribe `incubate` (revisor del paso 4, m-1).
    """
    try:
        early = " (early)" if event["early"] else ""
        return [
            *seen_lines(event),
            f"verdict: {event['verdict']}{early}: {'; '.join(event['reasons'])}",
        ]
    except (KeyError, TypeError, ValueError) as exc:
        raise Refused(
            f"the verdict recorded for {event.get('frozen_id')} is malformed "
            f"({type(exc).__name__}: {exc})",
            "verdict_invalid",
        ) from exc
