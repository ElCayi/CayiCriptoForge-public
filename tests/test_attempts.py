"""Los intentos anteriores de una prueba (backtest/attempts.py): cómo acabó cada uno."""

import hashlib
import json
import re
from pathlib import Path

import pandas as pd
import pytest

from cayiforge.backtest import attempts, band, chain, timestamp, trials
from cayiforge.backtest.attempts import ABANDONED, JUDGED, NOT_STARTED, UNKNOWN, VOID
from test_chain import loaded_by
from test_timestamp import (  # noqa: F401  (el fixture se usa por su nombre)
    git,
    git_repo,
    snapshot,
)

KEY = "k" * 64
DAYS, TOP = 2, 57  # la ventana de las congeladas de juguete y su tope de huecos (el 2 %)
ONLY = "A trial that saw its incubation is frozen again only if gaps left it with no verdict (void)"


def frozen_in(repo: Path, frozen_id: str, at: str, key: str = KEY, name: str = "grid") -> dict:
    """Commitea en `repo` una congelada de juguete y devuelve su evento `freeze`, sin apuntarlo.

    Solo con lo que lee de ella un reintento: los días de su incubación y su tope de huecos.
    """
    rules = {"days": DAYS, "gaps": {"max_gap_minutes": TOP}}
    content = json.dumps({"id": frozen_id, "trial_key": key, "incubation": rules}).encode()
    path = repo / chain.FROZEN / f"{frozen_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"congela {frozen_id}")
    return {
        "event": "freeze",
        "id": frozen_id,
        "name": name,
        "run_id": "20270101-000000-run-ab12",
        "trial_key": key,
        "sha256": hashlib.sha256(content).hexdigest(),
        "commit": git(repo, "rev-parse", "HEAD"),
        "at": at,
    }


def sha256_of(line: dict) -> str:
    """El sha256 de una línea recién apuntada, como lo calcula `chain.read`."""
    return hashlib.sha256(json.dumps(line, ensure_ascii=False).encode()).hexdigest()


def started(freeze: dict, checks: int = 0, days: int = DAYS) -> dict:
    """Apunta el `start` del intento de `freeze` y `checks` miradas sin veredicto; da el `start`.

    Como `incubate`: con la línea de su banda (la que ya tenga en la cadena o, si no, una de
    juguete que se apunta aquí) y una ventana de `days` días que empieza cuatro días después de
    su `freeze`, en punto. Con el reloj de verdad esa ventana aún no ha acabado: los tests que
    congelan otra vez tras un `void` con el reloj de verdad apagan `History.unfinished`.

    :param days: los de su incubación, los que sella su congelada.
    """
    root, frozen_id = trials.location(), freeze["id"]
    bands = chain.of(frozen_id, chain.read(root)).bands
    band_line = (
        bands[0].sha256
        if bands
        else sha256_of(band.append({"event": chain.BAND, "frozen_id": frozen_id}, root))
    )
    begin = pd.Timestamp(freeze["at"]).floor("h") + pd.Timedelta(days=4)
    start = band.append(
        {
            "event": "start",
            "frozen_id": frozen_id,
            "frozen_sha256": freeze["sha256"],
            "band_line_sha256": band_line,
            "start": begin.isoformat(),
            "end": (begin + pd.Timedelta(days=days)).isoformat(),
            "days": days,
        },
        root,
    )
    for _ in range(checks):
        band.append({"event": "check", "frozen_id": frozen_id}, root)
    return start


def windows_over(monkeypatch: pytest.MonkeyPatch) -> None:
    """Da por acabada la ventana de todo `void` (`History.unfinished`), para congelar otra vez.

    `freeze` y el panel miran con el reloj de verdad, y la ventana de `started` acaba después.
    """
    monkeypatch.setattr(attempts.History, "unfinished", lambda self, at: None)


def judged(freeze: dict, start: dict, outcome: str = VOID, **changes: object) -> dict:
    """Apunta el veredicto del intento de `freeze`: un `void` que se sostiene, salvo `changes`.

    Con la ventana entera de su `start` contada y cuatro minutos de hueco más que su tope (el 2 %).
    """
    minutes = start["days"] * 1440
    top = minutes * 2 // 100
    event = {
        "event": "verdict",
        "frozen_id": freeze["id"],
        "start_line_sha256": sha256_of(start),
        "band_line_sha256": start["band_line_sha256"],
        "now": start["end"],
        "final": True,
        "early": False,
        "verdict": outcome,
        "run": {
            "total_return": -0.1203,
            "max_drawdown": -0.2101,
            "status": "ok",
            "gap_minutes_unexecuted": 40,
        },
        "gaps": {"minutes": minutes, "gaps": top + 4},
        "thresholds": {
            "windows": 3,
            "total_return_p5": -0.25,
            "drawdown_depth_p95": 0.4,
            "total_return_p95": 0.6,
        },
        "reasons": [f"{top + 4} gap minutes, above the limit of {top}: no verdict, ever"],
    }
    return band.append(event | changes, trials.location())


def history(events: list[dict], repo: Path, before: str | None = None) -> attempts.History:
    """La historia de la prueba KEY con el registro de los tests y el git de `repo`."""
    return attempts.history(KEY, events, trials.location(), repo, before=before)


FIRST, SECOND, THIRD = (f"2027010{n}-101500-grid-ab1{n}" for n in (1, 2, 3))
AT = pd.Timestamp("2027-03-01T12:00:00+00:00")


def test_the_attempts_load_neither_the_runner_nor_nautilus() -> None:
    loaded = loaded_by("cayiforge.backtest.attempts")
    assert {"cayiforge.backtest.attempts", "cayiforge.backtest.chain"} <= loaded
    heavy = ("runner", "band", "incubate", "verdict", "trials", "timestamp", "freeze", "gaps")
    assert not {f"cayiforge.backtest.{name}" for name in heavy} & loaded
    assert not {m for m in loaded if m.split(".")[0] == "nautilus_trader"}


def test_a_trial_never_frozen_has_no_attempts(
    git_repo: Path,  # noqa: F811
) -> None:
    other = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00", key="another")
    started(other)
    found = history([other, {"event": "launch", "run_id": "x"}], git_repo)
    assert found.attempts == () and found.refusal is None and found.void_ids == frozenset()
    assert found.sealed(AT) == [] and attempts.passed(found) == "Not incubated before"
    # La cabeza de la cadena al leerla: lo que la nueva sella en `incubation_head`.
    assert found.head == chain.read(trials.location()).head is not None
    assert history([], git_repo / "nowhere").problem is not None  # sin git, no se sabe


def test_an_attempt_that_never_started_lets_it_freeze_again_and_is_sealed(
    git_repo: Path,  # noqa: F811
) -> None:
    # §6.1 = b: recongelar antes del `start` sigue dejando, pero queda sellado en la nueva, con
    # su fecha y los días que pasaron. Su banda no cuenta como haber arrancado.
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    for kind in (chain.HEADER, chain.BAND):
        band.append({"event": kind, "frozen_id": FIRST}, trials.location())
    found = history([first], git_repo)
    (attempt,) = found.attempts
    assert (attempt.ended, attempt.why, found.refusal) == (NOT_STARTED, None, None)
    entry = {
        "id": FIRST,
        "name": "grid",
        "run_id": first["run_id"],
        "frozen_sha256": first["sha256"],
        "freeze_commit": first["commit"],
        "frozen_at": "2027-01-01T10:15:00+00:00",
        "ended": "not_started",
    }
    assert found.sealed(AT) == [entry | {"idle_days": 59.07}]
    assert attempts.passed(found) == (
        "Frozen once (grid, never started): freezing it again is its 2nd attempt, sealed inside "
        "the new one"
    )
    assert attempts.told(found.sealed(AT)) == (
        "2nd attempt · the 1st never started (frozen 2027-01-01, 59.07 days before)"
    )
    # Con dos, los días de cada uno van hasta el siguiente: su entrada no cambia de una
    # congelada a la que la sigue.
    second = frozen_in(git_repo, SECOND, "2027-01-02T22:15:00+00:00", name="grid-2")
    both = history([first, second], git_repo)
    assert both.sealed(AT) == [
        entry | {"idle_days": 1.5},
        {
            "id": SECOND,
            "name": "grid-2",
            "run_id": second["run_id"],
            "frozen_sha256": second["sha256"],
            "freeze_commit": second["commit"],
            "frozen_at": "2027-01-02T22:15:00+00:00",
            "ended": "not_started",
            "idle_days": 57.57,
        },
    ]
    assert both.sealed(AT)[:1] == history([first, second], git_repo, before=SECOND).sealed(
        pd.Timestamp(second["at"])
    )
    assert attempts.passed(both).startswith(
        "Frozen 2 times before (grid, never started; grid-2, never started): freezing it again "
        "is its 3rd attempt"
    )
    assert attempts.told(both.sealed(AT)) == (
        "3rd attempt · before it: never started (1.5 days); never started (57.57 days)"
    )


def test_an_attempt_that_started_and_has_no_verdict_is_refused(
    git_repo: Path,  # noqa: F811
) -> None:
    # "Ya vio datos" es tener el `start`: sin veredicto es un abandono, con los `check` que sea.
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    started(first)
    found = history([first], git_repo)
    assert found.attempts[0].ended == ABANDONED and found.void_ids == frozenset()
    assert found.refusal == (
        f"already incubated as grid ({FIRST}): it started on 2027-01-05 and has no verdict (0 "
        f"checks). {ONLY}"
    )
    with pytest.raises(ValueError, match="already incubated as grid"):
        found.sealed(AT)
    band.append({"event": "check", "frozen_id": FIRST}, trials.location())
    today = f"{pd.Timestamp.now(tz='UTC'):%Y-%m-%d}"
    assert f"has no verdict (1 check, the last on {today}). {ONLY}" in str(
        history([first], git_repo).refusal
    )


@pytest.mark.parametrize(
    ("outcome", "early", "says"),
    [("fail", False, "fail on"), ("fail", True, "fail (early) on"), ("pass", False, "pass on"),
     ("review", False, "review on")],
)  # fmt: skip
def test_an_attempt_with_a_verdict_is_refused(
    git_repo: Path,  # noqa: F811
    outcome: str,
    early: bool,
    says: str,
) -> None:
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    judged(first, started(first, checks=2), outcome, early=early, final=not early)
    found = history([first], git_repo)
    today = f"{pd.Timestamp.now(tz='UTC'):%Y-%m-%d}"
    assert found.attempts[0].ended == JUDGED
    assert found.refusal == f"already incubated as grid ({FIRST}): {says} {today}. {ONLY}"


def test_an_attempt_with_no_verdict_by_gaps_lets_it_freeze_again_once_snapshotted(
    git_repo: Path,  # noqa: F811
) -> None:
    root = trials.location()
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    start = started(first, checks=1)
    verdict = judged(first, start)
    # Sin ancla, se niega: lo que ninguna foto lleva aún se puede quitar o editar sin rastro.
    loose = history([first], git_repo)
    assert loose.attempts[0].ended == VOID and loose.void_ids == {FIRST}
    assert loose.refusal == (
        f"grid ({FIRST}) ended with no verdict (void), but line 4 of {root / chain.LOG} is in no "
        "snapshot of the registry yet: take a snapshot (scripts/snapshot-registry.sh), and "
        "freeze again"
    )
    snapshot(git_repo, root)
    found = history([first], git_repo)
    assert found.refusal is None and found.void_ids == {FIRST}
    assert found.sealed(AT) == [
        {
            "id": FIRST,
            "name": "grid",
            "run_id": first["run_id"],
            "frozen_sha256": first["sha256"],
            "freeze_commit": first["commit"],
            "frozen_at": "2027-01-01T10:15:00+00:00",
            "ended": "void",
            "start": "2027-01-05T10:00:00+00:00",
            "end": "2027-01-07T10:00:00+00:00",
            "verdict_at": verdict["at"],
            "verdict_line_sha256": sha256_of(verdict),
            "total_return": -0.1203,
            "max_drawdown": -0.2101,
            "status": "ok",
            "minutes": 2880,
            "gap_minutes": 61,
            "max_gap_minutes": 57,
            "gap_minutes_unexecuted": 40,
            "thresholds": verdict["thresholds"],
            "reasons": ["61 gap minutes, above the limit of 57: no verdict, ever"],
        }
    ]
    assert attempts.void_lines(found.sealed(AT)) == [(FIRST, sha256_of(verdict))]
    assert attempts.passed(found) == (
        "Frozen once (grid, no verdict (void) at -12.03%): freezing it again is its 2nd attempt, "
        "sealed inside the new one"
    )
    day = f"{pd.Timestamp(verdict['at']):%Y-%m-%d}"
    assert attempts.told(found.sealed(AT)) == (
        f"2nd attempt · the 1st ended with no verdict (void) at -12.03% ({day})"
    )
    # Revertida del árbol, igual: la historia sale del registro y de git, no del árbol.
    git(git_repo, "revert", "--no-edit", first["commit"])
    assert history([first], git_repo).sealed(AT) == found.sealed(AT)
    # El tercer intento lleva los dos sin veredicto.
    second = frozen_in(git_repo, SECOND, "2027-07-08T10:15:00+00:00", name="grid-2")
    again = judged(second, started(second), run=verdict["run"] | {"total_return": 0.041})
    snapshot(git_repo, root)
    both, after = history([first, second], git_repo), pd.Timestamp(again["now"])
    assert both.void_ids == {FIRST, SECOND} and [a["id"] for a in both.sealed(after)] == [
        FIRST,
        SECOND,
    ]
    assert both.sealed(after)[0] == found.sealed(AT)[0]
    assert both.sealed(after)[1]["verdict_line_sha256"] == sha256_of(again)
    assert attempts.told(both.sealed(after)) == (
        "3rd attempt · 2 with no verdict (void) before it: -12.03%, +4.10%"
    )
    assert attempts.passed(both).startswith(
        "Frozen 2 times before (grid, no verdict (void) at -12.03%; grid-2, no verdict (void) at "
        "+4.10%): freezing it again is its 3rd attempt"
    )
    # Y uno que no arrancó entre medias, también.
    third = frozen_in(git_repo, THIRD, "2027-12-30T10:15:00+00:00", name="grid-3")
    later = history([first, second, third], git_repo).sealed(AT + pd.Timedelta(days=365))
    assert attempts.told(later) == (
        "4th attempt · before it: no verdict (void) at -12.03%; no verdict (void) at +4.10%; "
        "never started (61.07 days)"
    )


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"final": False}, "not a final verdict"),
        ({"early": True}, "not a final verdict"),
        ({"now": "2027-01-07T09:59:00+00:00"}, "it was written before its window ended"),
        ({"now": None}, "it is malformed (ValueError: None is not a date)"),
        ({"now": "2027-01-07T11:00:00"}, "is not a date with its time zone"),
        ({"now": "NaT"}, "is not a date with its time zone"),
        ({"start_line_sha256": "0" * 64}, "not the line of its start"),
        ({"band_line_sha256": "0" * 64}, "another band than its start"),
        (
            {"run": {"total_return": -0.25, "max_drawdown": -0.1, "status": "ok"}},
            "its figures are those of a fail, which outranks the gaps",
        ),
        (
            {"run": {"total_return": 0.1, "max_drawdown": -0.4, "status": "ok"}},
            "its figures are those of a fail, which outranks the gaps",
        ),
        ({"gaps": {"minutes": 2879, "gaps": 61}}, "it did not count its whole window"),
        ({"gaps": {"minutes": 2880, "gaps": 57}}, "its 57 gap minutes do not pass its limit of 57"),
        ({"gaps": {"error": "x"}}, "it is malformed (KeyError: 'minutes')"),
        ({"run": {"total_return": "x", "max_drawdown": -0.1}}, "are not finite numbers"),
        ({"gaps": {"minutes": 2880.0, "gaps": 61}}, "are not whole numbers"),
        ({"reasons": None}, "it is malformed (TypeError"),
    ],
)
def test_a_void_that_does_not_hold_is_not_a_ticket_to_freeze_again(
    git_repo: Path,  # noqa: F811
    changes: dict,
    says: str,
) -> None:
    # Una línea que dice `void` no basta: un suspenso pesa más que los huecos, y con a' un
    # `void` falso sería un billete de reintento.
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    judged(first, started(first), **changes)
    snapshot(git_repo, trials.location())
    found = history([first], git_repo)
    assert found.attempts[0].ended == UNKNOWN and found.void_ids == frozenset()
    refusal = str(found.refusal)
    assert refusal.startswith(
        f"already incubated as grid ({FIRST}), and its void verdict does not hold ("
    )
    assert says in refusal and refusal.endswith(ONLY)


def test_a_void_is_not_frozen_again_before_its_window_ends(
    git_repo: Path,  # noqa: F811
) -> None:
    # Revisor de Inc-10, M-1 (su sonda P2): un `void` escrito a mano a mitad de la ventana, con un
    # `now` falso, se sostiene línea a línea; pero `incubate` solo lo escribe acabada la ventana,
    # así que congelar otra vez antes de su `end` se niega.
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    start = started(first)
    judged(first, start)
    snapshot(git_repo, trials.location())
    found = history([first], git_repo)
    assert found.refusal is None and found.void_ids == {FIRST}
    end = pd.Timestamp(start["end"])
    early = end - pd.Timedelta(minutes=1)
    refused = (
        f"already incubated as grid ({FIRST}): its line says no verdict (void), but its window "
        f"ends at {start['end']}, after {early.isoformat()}, and incubate writes a void only once "
        f"the window is over. {ONLY}"
    )
    assert found.unfinished(early) == refused
    with pytest.raises(ValueError, match=re.escape(refused)):
        found.sealed(early)
    assert found.unfinished(end) is None and found.sealed(end)[0]["id"] == FIRST
    # Y una congelada nueva sellada antes de ese final no incuba.
    second = frozen_in(git_repo, SECOND, "2027-01-08T10:15:00+00:00", name="grid-2")
    frozen = sealed_in(SECOND, second["at"], found) | {"frozen_at": early.isoformat()}
    assert attempts.changed(frozen, [first, second], trials.location(), git_repo) == (
        f"the previous attempts sealed in {SECOND} no longer hold: {refused}"
    )


@pytest.mark.parametrize(
    ("case", "says"),
    [
        ("shorter", "its window is not as long as its sealed days"),
        ("longer", "its window is not as long as its sealed days"),
        ("before-its-freeze", "its window starts before its freeze"),
        ("too-early", "its window starts before its freeze"),
        ("no-band", "its band is not a band line of it in the chain"),
        ("band-of-another", "its band is not a band line of it in the chain"),
        ("just-in-time", None),
    ],
)
def test_a_void_whose_start_incubate_did_not_write_does_not_hold(
    git_repo: Path,  # noqa: F811
    case: str,
    says: str | None,
) -> None:
    # Revisor del cierre de Inc-10, M-1b: con un `start` a mano (la congelada nunca arrancó) y una
    # ventana ya pasada, el `void` abría el reintento sin esperar nada. La ventana de `incubate`
    # dura los días sellados, empieza tras el sello (con el margen de LATE) y nombra su banda.
    root = trials.location()
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    other = band.append({"event": chain.BAND, "frozen_id": SECOND}, root)
    own = band.append({"event": chain.BAND, "frozen_id": FIRST}, root)
    at, days = pd.Timestamp(first["at"]), pd.Timedelta(days=DAYS)
    begin = {
        "before-its-freeze": at - days - pd.Timedelta(days=1),  # la sonda C2: acaba antes
        "too-early": at - attempts.LATE - pd.Timedelta(seconds=1),
        "just-in-time": at - attempts.LATE,
    }.get(case, at + pd.Timedelta(minutes=45))
    long = {"shorter": days - pd.Timedelta(hours=1), "longer": days + pd.Timedelta(days=180)}
    band_line = {"no-band": "b" * 64, "band-of-another": sha256_of(other)}.get(case, sha256_of(own))
    start = band.append(
        {
            "event": "start",
            "frozen_id": FIRST,
            "frozen_sha256": first["sha256"],
            "band_line_sha256": band_line,
            "start": begin.isoformat(),
            "end": (begin + long.get(case, days)).isoformat(),
            "days": DAYS,
        },
        root,
    )
    judged(first, start)
    snapshot(git_repo, root)
    found = history([first], git_repo)
    if says is None:
        assert found.refusal is None and found.void_ids == {FIRST}
        return
    assert found.attempts[0].ended == UNKNOWN and found.void_ids == frozenset()
    assert str(found.refusal) == (
        f"already incubated as grid ({FIRST}), and its void verdict does not hold ({says}). {ONLY}"
    )


def test_the_margin_before_a_freeze_is_that_of_the_registry() -> None:
    assert attempts.LATE == timestamp.LATE  # attempts no carga timestamp: se copia


@pytest.mark.parametrize("case", ["another-json", "other-days", "not-in-git", "other-bytes"])
def test_a_void_must_be_of_what_its_freeze_committed(
    git_repo: Path,  # noqa: F811
    case: str,
) -> None:
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    written = dict(first)
    says = {
        "another-json": "its start is of another .json",
        "other-days": "its start is of other days",
        "not-in-git": "git cannot read configs/frozen/",
        "other-bytes": "is not what its freeze event says (sha256)",
    }[case]
    if case == "not-in-git":
        first["commit"] = git(git_repo, "rev-parse", "HEAD~1")
    elif case == "other-bytes":
        first["sha256"] = written["sha256"] = "0" * 64
    start = started(written if case != "another-json" else written | {"sha256": "0" * 64})
    if case == "other-days":
        root = trials.location()
        (root / chain.LOG).unlink()
        start = band.append({k: v for k, v in start.items() if k not in ("v", "at", "prev")}
                            | {"days": DAYS + 1}, root)  # fmt: skip
    judged(first, start)
    snapshot(git_repo, trials.location())
    found = history([first], git_repo)
    assert found.attempts[0].ended == UNKNOWN and says in str(found.refusal)


@pytest.mark.parametrize(
    "kinds", [["check"], ["start", "start"], ["start", "verdict", "verdict"], ["verdict"]]
)
def test_what_is_not_what_incubate_writes_is_refused(
    git_repo: Path,  # noqa: F811
    kinds: list[str],
) -> None:
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    for kind in kinds:
        band.append({"event": kind, "frozen_id": FIRST}, trials.location())
    found = history([first], git_repo)
    assert found.attempts[0].ended == UNKNOWN
    assert found.refusal == (
        f"already frozen as grid ({FIRST}), and what the chain of the incubations has of it "
        f"({', '.join(kinds)}) is not what incubate writes: how it ended is unknown. {ONLY}"
    )


def test_a_verdict_that_does_not_say_which_is_refused(
    git_repo: Path,  # noqa: F811
) -> None:
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    judged(first, started(first), verdict=None)
    found = history([first], git_repo)
    assert found.attempts[0].ended == UNKNOWN and "its verdict does not say which" in str(
        found.refusal
    )


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"commit": "demo"}, "has an id or a commit that `freeze` does not write"),
        ({"id": "../x"}, "has an id or a commit that `freeze` does not write"),
        ({"sha256": None}, "its freeze event does not say its sha256"),
        ({"at": "not a date"}, "its freeze event has a date that does not read"),
        # Revisor de Inc-10, m-6: NaT y una fecha sin zona pasaban, y luego rompían.
        ({"at": "NaT"}, "its freeze event has a date that does not read, or without its time"),
        ({"at": "2027-01-01T10:15:00"}, "has a date that does not read, or without its time"),
    ],
)
def test_a_freeze_event_that_freeze_did_not_write_is_refused(
    git_repo: Path,  # noqa: F811
    change: dict,
    says: str,
) -> None:
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00") | change
    found = history([first], git_repo)
    assert found.attempts[0].ended == UNKNOWN and says in str(found.refusal)
    assert str(found.refusal).endswith(f"how it ended is unknown. {ONLY}")


def test_two_freeze_events_of_one_id_are_refused(
    git_repo: Path,  # noqa: F811
) -> None:
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    found = history([first, first | {"trial_key": "another"}], git_repo)
    (attempt,) = found.attempts
    assert attempt.ended == UNKNOWN
    assert "the registry has 2 freeze events of it" in str(found.refusal)


def test_without_an_anchor_nothing_is_frozen_again(
    git_repo: Path,  # noqa: F811
) -> None:
    # Sin ancla, borrar la cadena convertiría un suspenso en "no arrancó", y editar su última
    # línea, un `fail` en `void`.
    root = trials.location()
    log = root / chain.LOG
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    judged(first, started(first), "fail")
    snapshot(git_repo, root)
    whole = log.read_bytes()
    assert history([first], git_repo).attempts[0].ended == JUDGED
    for content in (None, whole.splitlines(keepends=True)[0]):
        if content is None:
            log.unlink()
        else:
            log.write_bytes(content)
        found = history([first], git_repo)
        assert found.attempts == () and found.problem is not None
        assert found.refusal == (
            f"it cannot be known how the earlier freezes of a trial ended ({log} does not start "
            "with its snapshot refs/heads/registro: it was truncated, edited or restored from an "
            "older copy, so a band, a start or a verdict may be missing. Restore it whole "
            '(docs/backtest.md, "Restaurar desde la foto"): `git show refs/heads/registro:trials/'
            "incubation.jsonl`, and after it the lines of this one that are not in it): fix that "
            "before freezing"
        )
        with pytest.raises(ValueError, match="it cannot be known how"):
            found.sealed(AT)
    # También sin ningún intento: su banda tampoco podría apuntarse.
    assert history([], git_repo).refusal is not None
    # Una cadena que no cuadra, igual.
    log.write_bytes(whole + b"not json\n")
    assert f"({log}: line 4 is not JSON)" in str(history([first], git_repo).refusal)
    log.write_bytes(whole)
    assert history([first], git_repo).problem is None


def test_the_attempts_before_a_frozen_config_are_those_before_its_freeze_event(
    git_repo: Path,  # noqa: F811
) -> None:
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    second = frozen_in(git_repo, SECOND, "2027-01-02T10:15:00+00:00")
    third = frozen_in(git_repo, THIRD, "2027-01-03T10:15:00+00:00")
    events = [first, {"event": "launch"}, second, third]
    assert [a.id for a in history(events, git_repo).attempts] == [FIRST, SECOND, THIRD]
    assert [a.id for a in history(events, git_repo, before=THIRD).attempts] == [FIRST, SECOND]
    assert history(events, git_repo, before=FIRST).attempts == ()
    # Sin su evento, o con dos, no se sabe cuáles son los de antes.
    for wrong, n in (([first, second], 0), ([*events, third], 2)):
        found = history(wrong, git_repo, before=THIRD)
        assert found.problem == f"the registry has {n} freeze events of {THIRD}, not one"
        assert found.attempts == ()


def sealed_in(frozen_id: str, at: str, found: attempts.History) -> dict:
    """Lo que lleva una congelada nueva de sus intentos, como lo escribe `freeze.record`."""
    return {
        "id": frozen_id,
        "trial_key": KEY,
        "frozen_at": at,
        "incubation_head": found.head,
        "previous_attempts": found.sealed(pd.Timestamp(at)),
    }


def test_the_sealed_attempts_must_still_be_those_of_the_chain(
    git_repo: Path,  # noqa: F811
) -> None:
    root = trials.location()
    log = root / chain.LOG
    first = frozen_in(git_repo, FIRST, "2027-01-01T10:15:00+00:00")
    verdict = judged(first, started(first))
    snapshot(git_repo, root)
    second = frozen_in(git_repo, SECOND, "2027-07-08T10:15:00+00:00", name="grid-2")
    third = frozen_in(git_repo, THIRD, "2027-07-09T10:15:00+00:00", name="grid-3")
    events = [first, second, third]
    frozen = sealed_in(THIRD, third["at"], history([first, second], git_repo))
    assert [a["ended"] for a in frozen["previous_attempts"]] == ["void", "not_started"]
    assert frozen["incubation_head"] == sha256_of(verdict)

    def changed(content: dict, registry: list[dict] = events) -> str:
        return str(attempts.changed(content, registry, root, git_repo))

    assert attempts.changed(frozen, events, root, git_repo) is None
    # Lo que venga después en la cadena y no sea de sus intentos da igual.
    started(third)
    assert attempts.changed(frozen, events, root, git_repo) is None
    # Una congelada de antes de sellarlos, o que no dice cuándo se congeló.
    for missing in ("previous_attempts", "incubation_head"):
        said = changed({k: v for k, v in frozen.items() if k != missing})
        assert said.startswith(f"{THIRD} does not say its previous attempts")
    assert "does not say when it was frozen" in changed(frozen | {"frozen_at": None})
    # La lista sellada, retocada: una cifra, un intento de menos.
    void, unstarted = frozen["previous_attempts"]
    better = [void | {"total_return": 0.5}, unstarted]
    assert changed(frozen | {"previous_attempts": better}) == (
        f"the previous attempts sealed in {THIRD} are not those the registry and the chain of "
        f"the incubations give today (the 1st, {FIRST}: its total_return is 0.5 sealed, -0.1203 "
        "today): one of them changed after it was frozen"
    )
    assert "(1 sealed, 2 today)" in changed(
        frozen | {"previous_attempts": frozen["previous_attempts"][:1]}
    )
    shorter = [{k: v for k, v in void.items() if k != "reasons"}, unstarted]
    assert "(the 1st, " in changed(frozen | {"previous_attempts": shorter})
    assert "its reasons is missing sealed, [" in changed(frozen | {"previous_attempts": shorter})
    assert "does not say when it was frozen" in changed(frozen | {"frozen_at": "NaT"})
    assert "does not say when it was frozen" in changed(frozen | {"frozen_at": "2027-07-09"})
    # Un intento que no había arrancado y arranca después: ya no es el sellado.
    whole = log.read_bytes()
    started(second)
    assert changed(frozen).startswith(
        f"the previous attempts sealed in {THIRD} no longer hold: already incubated as grid-2 "
        f"({SECOND}): it started on 2027-07-12 and has no verdict"
    )
    log.write_bytes(whole)
    assert attempts.changed(frozen, events, root, git_repo) is None
    # La cabeza de la cadena al congelar ya no está: recortada o rehecha desde entonces.
    assert changed(frozen | {"incubation_head": "0" * 64}) == (
        f"the chain of the incubations no longer has the line it ended with when {THIRD} was "
        "frozen (incubation_head 000000000000): it was truncated or rebuilt since"
    )
    alone = sealed_in(FIRST, first["at"], history([], git_repo)) | {"incubation_head": None}
    assert attempts.changed(alone, events, root, git_repo) is None
    # Sin su evento `freeze`, o con la cadena rota, tampoco.
    assert f"the registry has 0 freeze events of {THIRD}" in changed(frozen, [first, second])
    log.write_bytes(whole + b"not json\n")
    assert changed(frozen) == f"{log}: line 6 is not JSON"


def test_ordinals() -> None:
    assert [attempts.ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 103, 111)] == [
        "1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "103rd", "111th"
    ]  # fmt: skip
    assert attempts.told([]) is None
