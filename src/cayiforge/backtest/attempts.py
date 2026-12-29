"""Los intentos anteriores de una prueba: cada vez que se congeló, y cómo acabó (Inc-10 = a').

Una prueba (`trial_key`) se congela una sola vez. Otra más, solo si la anterior no llegó a
arrancar su incubación o si los huecos la dejaron sin veredicto: un `void` dice que falló el
grabador, no la estrategia. Cada intento anterior es un evento `freeze` del
registro con su misma `trial_key` (el árbol no sirve: una congelada se revierte), y cómo acabó lo
dice la cadena de la incubación con los eventos de su id:

    ninguno (aunque tenga banda)         no arrancó                deja, y va sellado
    `start`, y nada más o solo `check`   abandono                  se niega
    `verdict` fail, pass o review        juzgada                   se niega
    `verdict` void que se sostiene       sin veredicto por huecos  deja, y va sellado
    `retired`, arrancara o no            abandono                  se niega
    otra forma                           no se sabe                se niega

"Ya vio datos" es tener el `start` (lo pesimista: desde que arranca, nada distingue "no miró" de
"miró y no llamó a `incubate`"). La congelada nueva lleva dentro, bajo su sello, la lista de sus
intentos anteriores (`previous_attempts`) y la cabeza de la cadena al congelar
(`incubation_head`); `incubate` comprueba en cada llamada que siguen siendo los de la cadena
(`changed`). Sin ancla no hay reintento: la cadena tiene que cuadrar y salir de cada foto local
del registro, y la línea de un `void` tiene que estar ya en una. Lo que no cubre, en
docs/backtest.md.

Puro, como chain.py, en el que se apoya: no carga `trials`, el runner ni Nautilus, y el panel lo
lee en cada GET. Fuera del hash del simulador (simulator.SIMULATOR): ningún backtest lo carga.
"""

import hashlib
import json
import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from cayiforge.backtest import chain

# Cómo acabó un intento. Los dos primeros dejan congelar otra vez, y van sellados en la nueva.
NOT_STARTED, VOID = "not_started", "void"
ABANDONED, JUDGED, UNKNOWN = "abandoned", "judged", "unknown"
DAY_MINUTES = 1440
# El margen de `timestamp.LATE` (aquí sin cargar `timestamp`; un test los ata): el `start` de un
# intento no puede ser anterior a su `freeze` más que eso. La incubación de verdad empieza en la
# barra siguiente al sello.
LATE = pd.Timedelta(minutes=10)
MISSING = object()  # un campo que una de las dos listas no tiene (`differs`)
ONLY = "A trial that saw its incubation is frozen again only if gaps left it with no verdict (void)"


@dataclass(frozen=True)
class Attempt:
    """Un intento anterior de una prueba: una vez que se congeló, y cómo acabó."""

    id: str
    name: str
    frozen_at: str | None  # el `at` de su evento `freeze` (ISO UTC); None si no lo dice
    ended: str  # NOT_STARTED, VOID, ABANDONED, JUDGED o UNKNOWN
    entry: dict | None  # como va en `previous_attempts` (sin `idle_days`); None si no deja
    why: str | None  # si no deja congelar otra vez, por qué: lo que dice `freeze`


@dataclass(frozen=True)
class Seen:
    """La cadena de la incubación leída una vez, y por qué no vale como ancla, si no vale."""

    read: chain.Chain
    problem: str | None


@dataclass(frozen=True)
class History:
    """Los intentos anteriores de una prueba, del primero al último, y la cadena que los dice."""

    attempts: tuple[Attempt, ...]
    hashes: tuple[str, ...]  # el sha256 de cada línea de la cadena al leerla
    problem: str | None  # por qué la cadena no vale como ancla; entonces no hay intentos

    @property
    def head(self) -> str | None:
        """La cabeza de la cadena al leerla: lo que la congelada sella en `incubation_head`."""
        return self.hashes[-1] if self.hashes else None

    @property
    def refusal(self) -> str | None:
        """Por qué la prueba no se congela otra vez, o None si se puede."""
        if self.problem:
            return (
                f"it cannot be known how the earlier freezes of a trial ended ({self.problem}): "
                "fix that before freezing"
            )
        return next((a.why for a in self.attempts if a.why), None)

    @property
    def void_ids(self) -> frozenset[str]:
        """Los ids de los intentos sin veredicto por huecos: en el árbol, no son "ya congelada".

        También el que aún no tiene su veredicto en una foto: no deja congelar todavía, pero lo
        que tiene que decir `freeze` es eso (`refusal`), no que la prueba ya está congelada.
        """
        return frozenset(a.id for a in self.attempts if a.ended == VOID)

    def unfinished(self, at: pd.Timestamp) -> str | None:
        """Por qué no se congela otra vez a la hora `at`: un `void` cuya ventana aún no acabó.

        `incubate` solo escribe un `void` acabada la ventana (es final), así que uno cuyo `end` es
        posterior a `at` lo apuntó alguien a mano, a mitad de una incubación que aún corría: la
        congelada nueva sería otra tirada (revisor de Inc-10, M-1). `at` es la hora de congelar,
        atada al sello de la nueva (`freeze.recorded_late`), y la ventana de un `void` que se
        sostiene dura los días sellados y no empieza antes de su `freeze` (`void_problems`): un
        `void` escrito a mano, aun con su `start` también a mano, obliga a esperar la ventana
        entera desde ese `freeze` (revisor del cierre de Inc-10, M-1b).

        :returns: el motivo para negarse, o None.
        """
        for attempt in self.attempts:
            if attempt.ended != VOID or attempt.entry is None:
                continue
            end = attempt.entry["end"]
            if instant(end) > at:
                return (
                    f"already incubated as {attempt.name} ({attempt.id}): its line says no verdict "
                    f"(void), but its window ends at {end}, after {at.isoformat()}, and incubate "
                    f"writes a void only once the window is over. {ONLY}"
                )
        return None

    def sealed(self, at: pd.Timestamp) -> list[dict]:
        """La lista `previous_attempts` de la congelada que se hace a la hora `at`.

        A cada intento que no arrancó le añade `idle_days`: los días que pasaron desde que se
        congeló hasta el siguiente intento (el último, hasta `at`), con dos decimales. Así la
        entrada de un intento es la misma en todas las congeladas que lo llevan.

        :param at: la hora de congelar la nueva (su `frozen_at`).
        :raises ValueError: si la prueba no se puede congelar otra vez (`refusal`), o no a esa
            hora (`unfinished`).
        """
        if refusal := self.refusal or self.unfinished(at):
            raise ValueError(refusal)
        out = []
        for n, attempt in enumerate(self.attempts):
            assert attempt.entry is not None and attempt.frozen_at is not None  # sin `refusal`
            entry = dict(attempt.entry)
            if attempt.ended == NOT_STARTED:
                later = self.attempts[n + 1].frozen_at if n + 1 < len(self.attempts) else None
                until = pd.Timestamp(later) if later else at
                idle = (until - pd.Timestamp(attempt.frozen_at)) / pd.Timedelta(days=1)
                entry["idle_days"] = round(idle, 2)
            out.append(entry)
        return out


def successor(frozen_id: str, events: Sequence[dict]) -> dict | None:
    """Da el evento `freeze` del siguiente intento de la misma prueba que `frozen_id`, si lo hay.

    Uno posterior solo se congela si este no arrancó o acabó sin veredicto por huecos
    (`History.refusal`), y entonces lo lleva sellado en su `previous_attempts`. Retirar este
    después lo convertiría en abandonado, y el nuevo se negaría para siempre (`attempts_changed`;
    revisor de la tanda B, M-A1). Por la `trial_key` de su evento `freeze`.

    :param events: los eventos del registro de pruebas, en orden (`trials.read`).
    """
    freezes = [e for e in events if e.get("event") == "freeze"]
    own = [n for n, e in enumerate(freezes) if e.get("id") == frozen_id]
    key = freezes[own[0]].get("trial_key") if own else None
    if not isinstance(key, str):
        return None
    later = freezes[own[0] + 1 :]
    return next((e for e in later if e.get("trial_key") == key and e.get("id") != frozen_id), None)


def look(root: Path, repo: Path) -> Seen:
    """Lee la cadena de la incubación de `root` y dice si vale como ancla de los intentos.

    Que cuadre (`prev`) y que empiece, byte a byte, por la de cada foto local del registro
    (`chain.not_grown`). Sin eso, borrarla convertiría un suspenso en "no arrancó", y editar su
    última línea, un `fail` en `void`.

    :param root: el directorio del registro.
    :param repo: el checkout en cuyo git están las fotos y las congeladas.
    """
    read = chain.read(root)
    if read.problems:
        return Seen(read, f"{root / chain.LOG}: {'; '.join(read.problems)}")
    return Seen(read, chain.not_grown(root, repo))


def history(
    trial_key: str,
    events: Sequence[dict],
    root: Path,
    repo: Path,
    *,
    before: str | None = None,
    seen: Seen | None = None,
) -> History:
    """Reúne los intentos anteriores de la prueba `trial_key` y cómo acabó cada uno.

    :param events: los eventos del registro de pruebas, en orden (`trials.read`).
    :param root: el directorio del registro, con la cadena de la incubación.
    :param repo: el checkout en cuyo git están las fotos y las congeladas.
    :param before: el id de una congelada de esta prueba: solo los intentos anteriores a su
        evento `freeze` (lo que selló). Sin él, todos: lo que sellaría una nueva.
    :param seen: la cadena ya leída (`look`), si ya se miró; si no, se mira.
    """
    seen = seen or look(root, repo)
    hashes = tuple(seen.read.hashes)
    freezes = [e for e in events if e.get("event") == "freeze"]
    earlier = freezes
    if before is not None:
        own = [n for n, e in enumerate(freezes) if e.get("id") == before]
        if len(own) != 1:
            why = f"the registry has {len(own)} freeze events of {before}, not one"
            return History((), hashes, seen.problem or why)
        earlier = freezes[: own[0]]
    if seen.problem:
        return History((), hashes, seen.problem)
    times = Counter(str(e.get("id")) for e in freezes)
    found = [
        classify(e, seen.read, root, repo, times[str(e.get("id"))])
        for e in earlier
        if e.get("trial_key") == trial_key
    ]
    return History(tuple(found), hashes, None)


def classify(freeze: dict, read: chain.Chain, root: Path, repo: Path, times: int) -> Attempt:
    """Dice cómo acabó el intento del evento `freeze`, con lo que la cadena `read` tiene de su id.

    :param times: cuántos eventos `freeze` tiene el registro con su id (`freeze` escribe uno).
    """
    frozen_id, name, at = str(freeze.get("id")), str(freeze.get("name")), freeze.get("at")
    who = f"{name} ({frozen_id})"

    def refused(ended: str, why: str) -> Attempt:
        return Attempt(frozen_id, name, at if isinstance(at, str) else None, ended, None, why)

    if problem := event_problem(freeze, times):
        return refused(
            UNKNOWN,
            f"already frozen as {who}, and {problem}: how it ended is unknown. {ONLY}",
        )
    base = {
        "id": frozen_id,
        "name": name,
        "run_id": freeze["run_id"],
        "frozen_sha256": freeze["sha256"],
        "freeze_commit": freeze["commit"],
        "frozen_at": at,
    }
    ours = chain.of(frozen_id, read)
    kinds = ours.kinds
    if ours.misplaced:
        return refused(
            UNKNOWN,
            f"already frozen as {who}, and its retired line in the chain of the incubations is "
            f"not its last one, or not the only one: how it ended is unknown. {ONLY}",
        )
    if (retired := ours.retired) is not None:
        # Inc-12 = c: retirar no abre ningún reintento, ni sin arrancar.
        return refused(
            ABANDONED,
            f"already frozen as {who}, and retired on {day(retired.event.get('at'))} "
            f"({retired.event.get('reason')}): a retired frozen is never frozen again. {ONLY}",
        )
    if not kinds:
        return Attempt(frozen_id, name, at, NOT_STARTED, base | {"ended": NOT_STARTED}, None)
    start, verdict = ours.start, ours.verdict
    if chain.misshapen(kinds) or start is None:
        return refused(
            UNKNOWN,
            f"already frozen as {who}, and what the chain of the incubations has of it "
            f"({', '.join(kinds)}) is not what incubate writes: how it ended is unknown. {ONLY}",
        )
    if verdict is None:
        checks = ours.checks
        last = f", the last on {day(checks[-1].event.get('at'))}" if checks else ""
        return refused(
            ABANDONED,
            f"already incubated as {who}: it started on {day(start.event.get('start'))} and has "
            f"no verdict ({len(checks)} check{'' if len(checks) == 1 else 's'}{last}). {ONLY}",
        )
    judged = verdict.event
    if not isinstance(judged.get("verdict"), str):
        return refused(
            UNKNOWN,
            f"already incubated as {who}, and its verdict does not say which: how it ended is "
            f"unknown. {ONLY}",
        )
    if judged["verdict"] != VOID:
        early = " (early)" if judged.get("early") else ""
        return refused(
            JUDGED,
            f"already incubated as {who}: {judged['verdict']}{early} on "
            f"{day(judged.get('at'))}. {ONLY}",
        )
    try:
        then = frozen_then(freeze, repo)
        problems = void_problems(freeze, start, verdict, then, ours.bands)
        entry = base | void_entry(start, verdict, then)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        problems = [f"it is malformed ({type(exc).__name__}: {exc})"]
        entry = None
    if problems or entry is None:
        return refused(
            UNKNOWN,
            f"already incubated as {who}, and its void verdict does not hold "
            f"({'; '.join(problems)}). {ONLY}",
        )
    if loose := chain.not_in_a_snapshot(root, repo, verdict.sha256):
        return refused(
            VOID,
            f"{who} ended with no verdict (void), but {loose}, and freeze again",
        )
    return Attempt(frozen_id, name, at, VOID, entry, None)


def event_problem(freeze: dict, times: int) -> str | None:
    """Dice qué le falta a un evento `freeze` para ser como los que escribe `freeze`, si algo."""
    if times != 1:
        return f"the registry has {times} freeze events of it"
    texts = ("id", "name", "run_id", "sha256", "commit", "at")
    missing = [k for k in texts if not isinstance(freeze.get(k), str)]
    if missing:
        return f"its freeze event does not say its {', '.join(missing)}"
    if not chain.ID.fullmatch(freeze["id"]) or not chain.COMMIT.fullmatch(freeze["commit"]):
        return "its freeze event has an id or a commit that `freeze` does not write"
    try:
        instant(freeze["at"])
    except ValueError:
        return "its freeze event has a date that does not read, or without its time zone"
    return None


def frozen_then(freeze: dict, repo: Path) -> dict:
    """Lee la congelada de un intento tal como la commiteó su `freeze`: de git, no del árbol.

    Puede estar revertida. Sus bytes tienen que ser los de su evento (`sha256`).

    :raises ValueError: si git no la da, o no es lo que escribió `freeze`.
    """
    path = (chain.FROZEN / f"{freeze['id']}.json").as_posix()
    commit = freeze["commit"]
    raw = chain.git_bytes(repo, "cat-file", "blob", f"{commit}:{path}")
    if raw is None:
        raise ValueError(f"git cannot read {path} at the commit of its freeze ({commit[:12]})")
    if hashlib.sha256(raw).hexdigest() != freeze["sha256"]:
        raise ValueError(f"{path} at {commit[:12]} is not what its freeze event says (sha256)")
    return json.loads(raw)


def void_problems(
    freeze: dict,
    start: chain.Line,
    verdict: chain.Line,
    then: dict,
    bands: Sequence[chain.Line],
) -> list[str]:
    """Dice por qué el `void` apuntado de un intento no lo dejaron los huecos, si no lo dejaron.

    Solo lo es con todo esto a la vez: final y no temprano, y escrito acabada su ventana (su
    `now`, no antes del `end` de su `start`); con el sha256 de la línea de su `start` y su misma
    banda, que es una línea `band` suya en la cadena; un `start` de los bytes que escribió su
    `freeze`, con una ventana de los días sellados que no empieza antes de ese `freeze` (salvo
    `LATE`); unas cifras que no son las de un suspenso con sus propios umbrales (un suspenso pesa
    más que los huecos: una línea que dice `void` con cifras de suspenso no vale); y la ventana
    entera contada, con más huecos que el tope sellado en esa congelada.

    La ventana, atada a su `freeze`, hace que un `start` escrito a mano tampoco abra el reintento
    antes de tiempo: su `end` cae al menos los días sellados después del `freeze`, y `unfinished`
    no deja congelar otra vez hasta entonces (revisor del cierre de Inc-10, M-1b).

    :param then: la congelada del intento, como la commiteó su `freeze` (`frozen_then`).
    :param bands: las líneas `band` de su id en la cadena (`chain.Recorded.bands`).
    :raises KeyError, TypeError, ValueError: si algo está mal formado.
    """
    s, v = start.event, verdict.event
    window = instant(s["end"]) - instant(s["start"])
    run, limits, gaps = v["run"], v["thresholds"], v["gaps"]
    rules = then["incubation"]
    days, top = rules["days"], rules["gaps"]["max_gap_minutes"]
    figures = (run["total_return"], run["max_drawdown"])
    bars = (limits["total_return_p5"], limits["drawdown_depth_p95"])
    if not all(isinstance(x, float) and math.isfinite(x) for x in (*figures, *bars)):
        raise ValueError("its figures or its thresholds are not finite numbers")
    counts = (gaps["minutes"], gaps["gaps"], days, top)
    if not all(isinstance(x, int) and not isinstance(x, bool) for x in counts):
        raise ValueError("its minutes, its gaps or its sealed limit are not whole numbers")
    return [
        what
        for what, wrong in (
            ("not a final verdict", v.get("final") is not True or v.get("early") is not False),
            (
                "it was written before its window ended",
                instant(v["now"]) < instant(s["end"]),
            ),
            ("not the line of its start", v.get("start_line_sha256") != start.sha256),
            ("another band than its start", v.get("band_line_sha256") != s["band_line_sha256"]),
            ("its start is of another .json", s["frozen_sha256"] != freeze["sha256"]),
            ("its start is of other days", s["days"] != days),
            ("its window is not as long as its sealed days", window != pd.Timedelta(days=days)),
            (
                "its window starts before its freeze",
                instant(s["start"]) < instant(freeze["at"]) - LATE,
            ),
            (
                "its band is not a band line of it in the chain",
                s["band_line_sha256"] not in {line.sha256 for line in bands},
            ),
            (
                "its figures are those of a fail, which outranks the gaps",
                figures[0] <= bars[0] or -figures[1] >= bars[1],
            ),
            ("it did not count its whole window", gaps["minutes"] != days * DAY_MINUTES),
            (f"its {gaps['gaps']} gap minutes do not pass its limit of {top}", gaps["gaps"] <= top),
        )
        if wrong
    ]


def void_entry(start: chain.Line, verdict: chain.Line, then: dict) -> dict:
    """Lo que se sella de un intento sin veredicto por huecos: cómo iba, de la línea del `void`.

    Las cifras son las de la ventana entera (un `void` siempre es final), medidas con huecos;
    `gap_minutes_unexecuted` dice cuántos minutos de ella no se ejecutaron.

    :raises KeyError, TypeError: si algo está mal formado.
    """
    s, v = start.event, verdict.event
    run, gaps = v["run"], v["gaps"]
    return {
        "ended": VOID,
        "start": s["start"],
        "end": s["end"],
        "verdict_at": v["at"],
        "verdict_line_sha256": verdict.sha256,
        "total_return": run["total_return"],
        "max_drawdown": run["max_drawdown"],
        "status": run["status"],
        "minutes": gaps["minutes"],
        "gap_minutes": gaps["gaps"],
        "max_gap_minutes": then["incubation"]["gaps"]["max_gap_minutes"],
        "gap_minutes_unexecuted": run.get("gap_minutes_unexecuted"),
        "thresholds": dict(v["thresholds"]),
        "reasons": list(v["reasons"]),
    }


def changed(frozen: dict, events: Sequence[dict], root: Path, repo: Path) -> str | None:
    """Dice por qué los intentos sellados en la congelada `frozen` ya no son los de la cadena.

    Lo comprueba `incubate` en cada llamada: recalcula la historia con los eventos `freeze`
    anteriores al suyo y la cadena de hoy, y tiene que salir exactamente la lista sellada (ids,
    sha256 de cada línea, cifras). Y la cabeza de la cadena al congelar (`incubation_head`) tiene
    que seguir en ella: desde ahí no se recorta sin que se note.

    :param frozen: el contenido de la congelada.
    :param events: los eventos del registro de pruebas, en orden.
    :returns: el motivo para no incubarla, o None si siguen siendo los suyos.
    """
    frozen_id, sealed = frozen.get("id"), frozen.get("previous_attempts")
    if not isinstance(sealed, list) or "incubation_head" not in frozen:
        return (
            f"{frozen_id} does not say its previous attempts (previous_attempts and "
            "incubation_head): it was frozen before they were sealed inside"
        )
    found = history(str(frozen.get("trial_key")), events, root, repo, before=str(frozen_id))
    if found.problem:  # la cadena, o su evento `freeze`: lo dice tal cual, como `incubate`
        return found.problem
    if refusal := found.refusal:
        return f"the previous attempts sealed in {frozen_id} no longer hold: {refusal}"
    head = frozen["incubation_head"]
    if head is not None and head not in found.hashes:
        return (
            f"the chain of the incubations no longer has the line it ended with when "
            f"{frozen_id} was frozen (incubation_head {str(head)[:12]}): it was truncated or "
            "rebuilt since"
        )
    at = frozen.get("frozen_at")
    try:
        when = instant(at)
    except ValueError:
        return f"{frozen_id} does not say when it was frozen (frozen_at = {at!r})"
    if early := found.unfinished(when):
        return f"the previous attempts sealed in {frozen_id} no longer hold: {early}"
    now = json.loads(json.dumps(found.sealed(when)))
    if now != sealed:
        return (
            f"the previous attempts sealed in {frozen_id} are not those the registry and the "
            f"chain of the incubations give today ({differs(sealed, now)}): one of them changed "
            "after it was frozen"
        )
    return None


def differs(sealed: list, now: list) -> str:
    """Dice lo primero en que difieren la lista sellada y la de hoy: cuántos, o el primer campo.

    :param sealed: la lista `previous_attempts` de la congelada.
    :param now: la que da hoy la historia, distinta.
    """
    if len(sealed) != len(now):
        return f"{len(sealed)} sealed, {len(now)} today"
    for n, (was, is_) in enumerate(zip(sealed, now, strict=True), start=1):
        if was == is_:
            continue
        if not isinstance(was, dict):
            return f"the {ordinal(n)} sealed is {was!r}"
        who = f"the {ordinal(n)}, {was.get('id')}"
        for key in [*was, *(k for k in is_ if k not in was)]:
            if was.get(key, MISSING) != is_.get(key, MISSING):
                then, today = (shown(d.get(key, MISSING)) for d in (was, is_))
                return f"{who}: its {key} is {then} sealed, {today} today"
    return "they differ"  # no llega: distintas, con el mismo largo, difieren en algo


def shown(value: object) -> str:
    """Un valor de una lista sellada, para decirlo: sin él, "missing"."""
    return "missing" if value is MISSING else json.dumps(value)


def void_lines(sealed: list[dict]) -> list[tuple[str, str]]:
    """El id y el sha256 de la línea del `void` de cada intento sin veredicto de una lista sellada.

    Las líneas que la foto del registro en GitHub tiene que llevar antes de que arranque la
    incubación de la congelada nueva (`timestamp.pushed`).
    """
    return [(a["id"], a["verdict_line_sha256"]) for a in sealed if a["ended"] == VOID]


def passed(history: History) -> str:
    """Lo que dice la comprobación de `freeze` cuando la prueba se puede congelar (otra vez)."""
    attempts = history.attempts
    if not attempts:
        return "Not incubated before"

    def one(attempt: Attempt) -> str:
        assert attempt.entry is not None  # sin `refusal`
        if attempt.ended == VOID:
            return f"{attempt.name}, no verdict (void) at {attempt.entry['total_return']:+.2%}"
        return f"{attempt.name}, never started"

    each = "; ".join(one(a) for a in attempts)
    times = "once" if len(attempts) == 1 else f"{len(attempts)} times before"
    before = f"Frozen {times} ({each})"
    return (
        f"{before}: freezing it again is its {ordinal(len(attempts) + 1)} attempt, sealed "
        "inside the new one"
    )


def told(sealed: list[dict]) -> str | None:
    """La frase de una congelada con intentos anteriores, de su lista sellada; None sin ninguno.

    La que enseñan el panel y `incubate`: "2nd attempt · the 1st ended with no verdict (void) at
    -12.03% (2027-07-07)".

    :raises KeyError, TypeError, ValueError: si la lista no es como la sella `freeze`.
    """
    if not sealed:
        return None
    nth = f"{ordinal(len(sealed) + 1)} attempt"
    voids = [a for a in sealed if a["ended"] == VOID]
    if len(sealed) == 1:
        (a,) = sealed
        if a["ended"] == VOID:
            how = (
                f"ended with no verdict (void) at {a['total_return']:+.2%} ({day(a['verdict_at'])})"
            )
        else:
            how = f"never started (frozen {day(a['frozen_at'])}, {a['idle_days']:g} days before)"
        return f"{nth} · the 1st {how}"
    if len(voids) == len(sealed):
        figures = ", ".join(f"{a['total_return']:+.2%}" for a in voids)
        return f"{nth} · {len(voids)} with no verdict (void) before it: {figures}"
    each = "; ".join(
        f"no verdict (void) at {a['total_return']:+.2%}"
        if a["ended"] == VOID
        else f"never started ({a['idle_days']:g} days)"
        for a in sealed
    )
    return f"{nth} · before it: {each}"


def ordinal(n: int) -> str:
    """Un ordinal en inglés: 1st, 2nd, 3rd, 4th, 11th, 21st."""
    suffix = "th" if n % 100 in (11, 12, 13) else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def instant(value: object) -> pd.Timestamp:
    """Lee un instante ISO con su zona, como los que escriben `freeze` e `incubate`.

    :raises ValueError: si no es un texto, no se lee, es NaT o no lleva zona (comparado con uno
        que sí, daría `TypeError`).
    """
    if not isinstance(value, str):
        raise ValueError(f"{value!r} is not a date")
    read = pd.Timestamp(value)
    if pd.isna(read) or read.tzinfo is None:
        raise ValueError(f"{value!r} is not a date with its time zone")
    return read


def day(value: object) -> str:
    """La fecha de un instante ISO, o "an unknown date" si no se lee."""
    try:
        return f"{pd.Timestamp(str(value)):%Y-%m-%d}"
    except ValueError:
        return "an unknown date"
