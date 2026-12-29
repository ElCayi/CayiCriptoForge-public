"""El lector puro de la cadena de la incubación (backtest/chain.py)."""

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from cayiforge.backtest import band, chain, incubate, timestamp, trials
from test_timestamp import (  # noqa: F401  (el fixture se usa por su nombre)
    git,
    git_repo,
    snapshot,
)

HEAVY = ("runner", "band", "incubate", "verdict", "trials", "timestamp", "freeze", "gaps")


def loaded_by(module: str) -> set[str]:
    """Los módulos que quedan cargados tras importar `module` en un proceso limpio."""
    code = f"import sys, {module}; print(' '.join(sys.modules))"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    return set(done.stdout.split())


def test_reading_the_chain_loads_neither_the_runner_nor_nautilus() -> None:
    # Inc-10: la página de Incubación del panel lo lee en cada GET, sin el simulador.
    loaded = loaded_by("cayiforge.backtest.chain")
    assert "cayiforge.backtest.chain" in loaded
    assert not {f"cayiforge.backtest.{name}" for name in HEAVY} & loaded
    assert not {m for m in loaded if m.split(".")[0] == "nautilus_trader"}


def test_its_copies_are_the_originals(
    git_repo: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Lo que repite de `trials` y `timestamp` para no cargarlos: que no se separe de ellos.
    assert chain.REGISTRY == trials.LOG and chain.SNAPSHOT_DIR == timestamp.SNAPSHOT_DIR
    assert chain.SNAPSHOTS == trials.SNAPSHOTS and chain.FROZEN == trials.FROZEN
    assert chain.ID.pattern == trials.ID.pattern and chain.COMMIT.pattern == trials.COMMIT.pattern
    assert chain.GIT_CONFIG_FILES == trials.GIT_CONFIG_FILES
    assert (chain.LOG, chain.DRAFTS) == (band.LOG, band.DRAFTS)
    assert (chain.HEADER, chain.START, chain.CHECK, chain.VERDICT) == (
        incubate.HEADER,
        incubate.START,
        incubate.CHECK,
        incubate.VERDICT,
    )
    # El entorno de git, con lo que hereda un hook y la config de quien lo lanza.
    for name, value in (
        ("GIT_DIR", "/elsewhere/.git"),
        ("GIT_INDEX_FILE", "x"),
        ("GIT_CONFIG_SYSTEM", "/etc/gitconfig"),
        ("GIT_SSH_COMMAND", "false"),
    ):
        monkeypatch.setenv(name, value)
    assert chain.own_env() == trials.own_env()
    for name in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_SSH_COMMAND"):
        monkeypatch.delenv(name)
    monkeypatch.delenv("GIT_CONFIG_SYSTEM")
    # Git: la salida, el fallo y lo que no se puede lanzar.
    assert chain.own_git(git_repo, "rev-parse", "HEAD") == trials.own_git(
        git_repo, "rev-parse", "HEAD"
    )
    assert chain.git_bytes(git_repo, "rev-parse", "HEAD") == trials.git_bytes(
        git_repo, "rev-parse", "HEAD"
    )
    assert chain.git_bytes(git_repo, "rev-parse", "nothing") is None
    assert chain.git_bytes(tmp_path / "nowhere", "status") is None
    with pytest.raises(subprocess.CalledProcessError):
        chain.own_git(git_repo, "rev-parse", "--verify", "nothing")
    # Las fotos: la rama local y las de cada remoto, se llame como se llame.
    assert chain.snapshots(git_repo) == trials.snapshots(git_repo) == []
    head = git(git_repo, "rev-parse", "HEAD")
    for ref in ("refs/heads/registro", "refs/remotes/origin/registro", "refs/remotes/up/registro"):
        git(git_repo, "update-ref", ref, head)
    git(git_repo, "update-ref", "refs/remotes/origin/main", head)
    for remotes in ([], ["origin"], ["origin", "up"]):
        found = chain.snapshots(git_repo, remotes)
        assert found == trials.snapshots(git_repo, remotes) and len(found) == 3


@pytest.mark.parametrize(
    "content",
    [
        None,
        b"",
        b'{"event": "a", "prev": null}\n',
        b'{"event": "a", "prev": null}\n{"event": "b", "prev": "nothing"}\n',
        b'{"event": "a", "prev": null}\nnot json\n[1]\n\xff\xfe\n{"event": "c"}\n',
        b'{"event": "a", "prev": null}\n{"event": "cut',
    ],
)
def test_it_reads_a_chain_as_the_registry_is_read(tmp_path: Path, content: bytes | None) -> None:
    if content is not None:
        (tmp_path / chain.LOG).write_bytes(content)
    ours, theirs = chain.read(tmp_path), trials.read(tmp_path, chain.LOG)
    assert (ours.events, ours.problems, ours.hashes) == (
        theirs.events,
        theirs.problems,
        theirs.hashes,
    )
    assert ours.head == theirs.head


def test_it_reads_what_band_append_writes(tmp_path: Path) -> None:
    lines = [band.append({"event": kind, "frozen_id": "x"}, tmp_path) for kind in ("a", "b")]
    read = chain.read(tmp_path)
    assert read.events == lines and not read.problems
    assert read.hashes == [incubate.line_sha256(line) for line in lines]
    assert read.hashes[0] == lines[1]["prev"] and read.head == read.hashes[1]
    # El registro de pruebas es otra cadena igual, con su nombre.
    trials.append({"event": "x"}, tmp_path)
    assert chain.read(tmp_path, chain.REGISTRY).events == trials.read(tmp_path).events


def recorded(root: Path, *kinds: str, frozen_id: str = "x") -> list[dict]:
    """Apunta en la cadena de `root` un evento de cada clase de `kinds`, de `frozen_id`."""
    return [band.append({"event": kind, "frozen_id": frozen_id}, root) for kind in kinds]


def test_what_is_recorded_of_a_frozen_config_comes_sorted_by_kind(tmp_path: Path) -> None:
    recorded(tmp_path, "band_header", "band_header", "band", "start", "check")
    recorded(tmp_path, "start", frozen_id="another")
    recorded(tmp_path, "check", "verdict")
    read = chain.read(tmp_path)
    ours = chain.of("x", read)
    assert [line.event["event"] for line in ours.headers] == ["band_header", "band_header"]
    assert len(ours.bands) == 1 and ours.bands[0].sha256 == read.hashes[2]
    assert ours.kinds == ["start", "check", "check", "verdict"]
    assert ours.start is not None and ours.start.sha256 == read.hashes[3]
    assert [line.sha256 for line in ours.checks] == [read.hashes[4], read.hashes[6]]
    assert ours.verdict is not None and ours.verdict.sha256 == read.hashes[7]
    nobody = chain.of("nobody", read)
    assert (nobody.headers, nobody.bands, nobody.incubation) == ((), (), ())
    assert nobody.start is None and nobody.verdict is None and nobody.kinds == []
    # Con la cadena rota, eventos y hashes no van a la par: no se reparte.
    with open(tmp_path / chain.LOG, "ab") as f:
        f.write(b"not json\n")
    with pytest.raises(ValueError, match="the chain does not hold: line 9 is not JSON"):
        chain.of("x", chain.read(tmp_path))


def test_the_shape_of_what_incubate_writes() -> None:
    for kinds in ([], ["start"], ["start", "check", "check"], ["start", "check", "verdict"]):
        assert not chain.misshapen(kinds), kinds
    for kinds in (
        ["check"],
        ["verdict"],
        ["start", "start"],
        ["start", "verdict", "verdict"],
        ["start", "verdict", "check"],
    ):
        assert chain.misshapen(kinds), kinds


def header(windows: int, frozen_id: str = "x", **more: object) -> dict:
    """Una cabecera de banda de juguete, con `windows` ventanas."""
    listed = [{"start": f"w{k}", "end": f"w{k + 1}"} for k in range(windows)]
    return {"frozen_id": frozen_id, "band_sha256": "b", "windows": listed, **more}


def draft(root: Path, planned: dict, rows: int, frozen_id: str = "x", tail: bytes = b"") -> Path:
    """Escribe el borrador de una banda como lo deja `band.resumed`, con `rows` ventanas hechas."""
    path = root / chain.DRAFTS / f"{frozen_id}.jsonl"
    path.parent.mkdir(exist_ok=True)
    lines = [{"header": planned}, *({"k": k, "total_return": 0.1} for k in range(rows))]
    path.write_bytes("".join(json.dumps(line) + "\n" for line in lines).encode() + tail)
    return path


def test_the_state_of_a_band_from_nothing_to_recorded(tmp_path: Path) -> None:
    root = tmp_path
    deadline = pd.Timestamp("2026-01-05 16:00", tz="UTC")  # ya pasado

    def state(when: pd.Timestamp | None = None) -> chain.BandState:
        return chain.band_state("x", root, chain.read(root), when)

    # Sin nada apuntado: ni cabecera ni ventanas.
    assert state(deadline) == chain.BandState(False, None, None, 0, deadline.isoformat(), None)
    # Comprometida: su cabecera, con cuántas ventanas, y si llegó a tiempo.
    planned = header(5)
    pledge = band.append({"event": chain.HEADER, **planned}, root)
    at = pd.Timestamp(pledge["at"])
    assert state() == chain.BandState(False, pledge["at"], 5, 0, None, None)
    assert state(at).on_time is True and state(at - pd.Timedelta(seconds=1)).on_time is False
    # A medias: las ventanas de su borrador, que es el de esa cabecera.
    path = draft(root, planned, 3)
    assert (state().done, state().planned, state().recorded) == (3, 5, False)
    # Una línea a medio escribir no cuenta, ni una fuera de su orden, ni lo que la siga.
    draft(root, planned, 3, tail=b'{"k": 3, "total_')
    assert state().done == 3
    draft(root, planned, 2, tail=b'{"k": 7}\n{"k": 3}\n')
    assert state().done == 2
    # El borrador de otra cabecera (otro catálogo, otro código) se empezaría de nuevo: 0.
    draft(root, planned | {"band_sha256": "other"}, 3)
    assert state().done == 0
    path.write_bytes(b"\xff not json\n")
    assert state().done == 0
    # Una cabecera nueva (un --pull entre medias) es la que cuenta desde entonces.
    wider = header(6)
    band.append({"event": chain.HEADER, **wider}, root)
    draft(root, planned, 3)
    assert (state().planned, state().done) == (6, 0)
    draft(root, wider, 4)
    assert (state().planned, state().done) == (6, 4)
    # Apuntada: todas, las descartadas también; y su cabecera es la última anterior a ella.
    rows = [{"start": f"w{k}"} for k in range(6)]
    band.append({"event": chain.BAND, **wider, "skipped": rows[:2], "windows": rows[2:]}, root)
    band.append({"event": chain.HEADER, **header(9)}, root)  # una posterior, a mano: no cuenta
    path.unlink()
    assert state(deadline) == chain.BandState(
        True, chain.read(root).events[1]["at"], 6, 6, deadline.isoformat(), False
    )
    # La de otra congelada no se mezcla.
    assert chain.band_state("another", root, chain.read(root)).pledged_at is None
    # A2b: con el plazo en su cabecera (las de `incubate`, desde la tanda A), sin pasarlo.
    other = header(2, "y", start="2026-01-05T10:00:00+00:00", deadline=deadline.isoformat())
    pledge = band.append({"event": chain.HEADER, **other}, root)
    read = chain.band_state("y", root, chain.read(root))
    assert (read.deadline, read.on_time) == (deadline.isoformat(), False)
    later = pd.Timestamp(pledge["at"]).isoformat()
    assert chain.band_state("y", root, chain.read(root), pd.Timestamp(later)).on_time is True
    # Dos bandas (solo a mano): lo dice, como `incubate`, en vez de dar la primera (revisor de
    # Inc-10, m-5).
    band.append({"event": chain.BAND, **wider, "skipped": [], "windows": rows}, root)
    with pytest.raises(ValueError, match="x has 2 bands: it must have one"):
        state()


def test_the_daily_paths_of_a_band_are_read_and_checked_against_its_line(tmp_path: Path) -> None:
    # §3 del run 41: el abanico de la página, sin el runner.
    root = tmp_path
    assert chain.band_days("x", root) is None  # sin banda apuntada
    windows = [{"start": f"w{k}", "total_return": 0.1 * k} for k in range(3)]
    paths = [{"total_return": [0.0, 0.1 * k], "max_drawdown": [0.0, -0.01 * k]} for k in range(3)]
    sha256 = band.write_days(root, "x", 2, windows, paths)
    path = root / chain.BAND_DAYS / "x.json"
    # Sin su línea, solo su temporal (con punto: la foto no lo lleva; revisor de la tanda A, M-1).
    assert [p.name for p in path.parent.iterdir()] == [".x.json.tmp"]
    rows = [{"start": "w9"}]  # una descartada: no está en el archivo
    band.append({"event": chain.BAND, "frozen_id": "x", "skipped": rows, "windows": windows,
                 "days_sha256": sha256}, root)  # fmt: skip
    band.settle_days(root, "x", "0" * 64)  # un temporal que no es el de su línea se queda
    assert not path.exists()
    band.settle_days(root, "x", sha256)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == sha256
    assert not [p.name for p in path.parent.iterdir() if p.name.startswith(".")]  # sin su .tmp
    read = chain.band_days("x", root)
    assert read == {
        "frozen_id": "x",
        "days": 2,
        "windows": [{"index": k, "start": f"w{k}", **paths[k]} for k in range(3)],
    }
    # Retocado, perdido o de otra banda: se niega, y dice cómo restaurarlo.
    kept = path.read_bytes()
    path.write_bytes(kept.replace(b"0.1", b"0.2", 1))
    restore = re.escape(
        f"restore it from the snapshot of the registry: `git show registro:trials/band-days/"
        f"x.json > {path}`"
    )
    changed = f"is not the one its band records .another sha256.: {restore}"
    with pytest.raises(ValueError, match=changed):
        chain.band_days("x", root)
    path.unlink()
    lost = f"no {re.escape(str(path))}, the daily paths of its band: {restore}"
    with pytest.raises(ValueError, match=lost):
        chain.band_days("x", root)
    # Uno sin su camino entero no se escribe.
    with pytest.raises(band.Refused, match="window 1 of the band of y .w1. has no path of 2 days"):
        band.write_days(root, "y", 2, windows, [paths[0], None, paths[2]])
    path.write_bytes(kept)
    band.append({"event": chain.BAND, "frozen_id": "x", "skipped": [], "windows": windows}, root)
    with pytest.raises(ValueError, match="x has 2 bands: it must have one"):
        chain.band_days("x", root)


def test_a_line_is_anchored_once_a_local_snapshot_has_it(
    git_repo: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    root = tmp_path / "trials"
    recorded(root, "start", "verdict")
    start, verdict = chain.read(root).hashes
    said = chain.not_in_a_snapshot(root, git_repo, verdict) or ""
    assert said == (
        f"line 2 of {root / chain.LOG} is in no snapshot of the registry yet: take a snapshot "
        "(scripts/snapshot-registry.sh)"
    )
    # Con una foto que solo lleva la primera línea, la segunda sigue sin ancla.
    whole = (root / chain.LOG).read_bytes()
    (root / chain.LOG).write_bytes(whole.splitlines(keepends=True)[0])
    snapshot(git_repo, root)
    (root / chain.LOG).write_bytes(whole)
    assert chain.not_in_a_snapshot(root, git_repo, start) is None
    assert "line 2 of" in str(chain.not_in_a_snapshot(root, git_repo, verdict))
    assert chain.not_grown(root, git_repo) is None
    # Con la foto de después, ya.
    snapshot(git_repo, root)
    assert chain.not_in_a_snapshot(root, git_repo, verdict) is None
    # Una línea que no está en la cadena, y un git que no contesta: tampoco.
    other = hashlib.sha256(b"x").hexdigest()
    assert f"the line {other[:12]} is not in" in str(chain.not_in_a_snapshot(root, git_repo, other))
    assert "git cannot say which snapshots" in str(
        chain.not_in_a_snapshot(root, tmp_path / "nowhere", verdict)
    )
    assert "git cannot say which snapshots" in str(chain.not_grown(root, tmp_path / "nowhere"))


@pytest.mark.parametrize(
    ("age", "says"),
    [
        (pd.Timedelta(days=2), None),
        (pd.Timedelta(days=2.5), None),
        (pd.Timedelta(hours=72), "72.0 h ago: --pull within 11.3 h"),
        (pd.Timedelta(days=4), "no longer come from its API"),
    ],
)
def test_it_warns_when_the_last_minute_is_older_than_two_days_and_a_half(
    age: pd.Timedelta, says: str | None
) -> None:
    now = pd.Timestamp("2026-12-05 12:00", tz="UTC")
    warned = chain.stale(now - age, now)
    assert warned is None if says is None else says in str(warned)
    assert "no 1m bar" in str(chain.stale(None, now))
    # Con el 1m ya en el final de la incubación, calla, como en `incubate` (revisor de Inc-10, m-5).
    assert chain.stale(now - age, now, end=now - age) is None
    assert chain.stale(now - age, now, end=now - age + pd.Timedelta(minutes=1)) == warned
