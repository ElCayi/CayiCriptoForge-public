import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from cargo_lock_age import (
    AGES,
    CRATES_IO,
    CargoLockError,
    Fetch,
    main,
    problems,
    projects,
    record,
)

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=30)
SUM_A = "a" * 64
SUM_B = "b" * 64


def _lock(project: Path, packages: list[tuple[str, str, str | None, str | None]]) -> None:
    """Escribe un Cargo.lock con el proyecto y `packages` (nombre, versión, source, checksum)."""
    text = ['version = 4\n\n[[package]]\nname = "demo"\nversion = "0.1.0"\n']
    for name, version, source, checksum in packages:
        entry = f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
        if source is not None:
            entry += f'source = "{source}"\n'
        if checksum is not None:
            entry += f'checksum = "{checksum}"\n'
        text.append(entry)
    project.mkdir(parents=True, exist_ok=True)
    (project / "Cargo.lock").write_text("\n".join(text))
    if not (project / "Cargo.toml").exists():
        _manifest(project, 'serde_json = "=1.0.154"')


def _manifest(project: Path, dependencies: str, extra: str = "") -> None:
    """Escribe el Cargo.toml del proyecto `demo` con esas líneas de `[dependencies]`."""
    (project / "Cargo.toml").write_text(
        f'[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\n{dependencies}\n{extra}'
    )


def _ages(project: Path, entries: list[tuple[str, str, datetime, str]]) -> None:
    text = [
        f'[[crate]]\nname = "{n}"\nversion = "{v}"\n'
        f'created_at = "{d.isoformat().replace("+00:00", "Z")}"\nchecksum = "{c}"\n'
        for n, v, d, c in entries
    ]
    (project / AGES).write_text("\n".join(text))


def test_old_enough_and_matching_passes(tmp_path: Path) -> None:
    _lock(tmp_path, [("itoa", "1.0.19", CRATES_IO, SUM_A), ("serde", "1.0.228", CRATES_IO, SUM_B)])
    _ages(tmp_path, [("itoa", "1.0.19", OLD, SUM_A), ("serde", "1.0.228", OLD, SUM_B)])
    assert problems(tmp_path, NOW) == []


def test_two_days_old_fails(tmp_path: Path) -> None:
    _lock(tmp_path, [("itoa", "1.0.19", CRATES_IO, SUM_A)])
    _ages(tmp_path, [("itoa", "1.0.19", NOW - timedelta(days=2), SUM_A)])
    assert [line.split(":")[0] for line in problems(tmp_path, NOW)] == ["itoa 1.0.19"]


def test_the_date_is_said_in_utc(tmp_path: Path) -> None:
    _lock(tmp_path, [("itoa", "1.0.19", CRATES_IO, SUM_A)])
    (tmp_path / AGES).write_text(
        f'[[crate]]\nname = "itoa"\nversion = "1.0.19"\n'
        f'created_at = "2026-12-11T01:30:00+14:00"\nchecksum = "{SUM_A}"\n'
    )
    assert problems(tmp_path, NOW) == [
        "itoa 1.0.19: published 2026-12-10 11:30 UTC, less than 7 days ago"
    ]


def test_exactly_seven_days_passes(tmp_path: Path) -> None:
    _lock(tmp_path, [("itoa", "1.0.19", CRATES_IO, SUM_A)])
    _ages(tmp_path, [("itoa", "1.0.19", NOW - timedelta(days=7), SUM_A)])
    assert problems(tmp_path, NOW) == []


def test_a_package_without_an_entry_fails(tmp_path: Path) -> None:
    # Un typosquat (proc-macro1 por proc-macro2) que se cuela en el lock no tiene fecha apuntada.
    _lock(
        tmp_path,
        [
            ("proc-macro2", "1.0.107", CRATES_IO, SUM_A),
            ("proc-macro1", "1.0.107", CRATES_IO, SUM_B),
        ],
    )
    _ages(tmp_path, [("proc-macro2", "1.0.107", OLD, SUM_A)])
    assert problems(tmp_path, NOW) == [
        f"proc-macro1 1.0.107: not in {AGES} (record it with --record)"
    ]


def test_a_checksum_that_does_not_match_fails(tmp_path: Path) -> None:
    _lock(tmp_path, [("itoa", "1.0.19", CRATES_IO, SUM_A)])
    _ages(tmp_path, [("itoa", "1.0.19", OLD, SUM_B)])
    assert "checksum" in problems(tmp_path, NOW)[0]


def test_an_entry_that_is_no_longer_locked_fails(tmp_path: Path) -> None:
    _lock(tmp_path, [("itoa", "1.0.19", CRATES_IO, SUM_A)])
    _ages(tmp_path, [("itoa", "1.0.19", OLD, SUM_A), ("ryu", "1.0.23", OLD, SUM_B)])
    assert problems(tmp_path, NOW) == [
        f"ryu 1.0.23: in {AGES} but not in Cargo.lock (re-run --record)"
    ]


@pytest.mark.parametrize(
    "source",
    [
        "git+https://github.com/serde-rs/json?rev=abc#abc",
        "sparse+https://example.org/index/",
        "registry+https://github.com/rust-lang/crates.io-index.evil",
    ],
)
def test_another_source_fails_loudly(tmp_path: Path, source: str) -> None:
    _lock(tmp_path, [("serde_json", "1.0.154", source, SUM_A)])
    _ages(tmp_path, [("serde_json", "1.0.154", OLD, SUM_A)])
    with pytest.raises(CargoLockError, match="expected registry"):
        problems(tmp_path, NOW)


def test_a_locked_package_without_checksum_fails_loudly(tmp_path: Path) -> None:
    _lock(tmp_path, [("itoa", "1.0.19", CRATES_IO, None)])
    _ages(tmp_path, [("itoa", "1.0.19", OLD, SUM_A)])
    with pytest.raises(CargoLockError, match="checksum"):
        problems(tmp_path, NOW)


def test_only_the_project_itself_goes_without_source(tmp_path: Path) -> None:
    # Un paquete de ruta (o uno al que le quitaron el source) no se comprobaría: no vale.
    _lock(tmp_path, [("helper", "0.1.0", None, None)])
    _ages(tmp_path, [])
    with pytest.raises(CargoLockError, match="without source"):
        problems(tmp_path, NOW)
    _lock(tmp_path, [])
    assert problems(tmp_path, NOW) == []


@pytest.mark.parametrize(
    ("dependencies", "extra"),
    [
        ('serde_json = { version = "=1.0.154", features = ["raw_value"] }', ""),
        ('serde_json = "1.0.154"', ""),
        ('serde_json = "=1.0"', ""),
        ('serde_json = "=1.0.154"', '[dev-dependencies]\nitoa = "1"\n'),
        ('serde_json = "=1.0.154"', "[target.'cfg(unix)'.dependencies]\nitoa = { path = \"x\" }\n"),
        ('serde_json = "=1.0.154"', '[patch.crates-io]\nserde_json = { git = "https://x" }\n'),
        # Menor 8 del revisor 3: las features de una dependencia, por otra puerta.
        ('serde_json = "=1.0.154"', '[features]\ndefault = ["serde_json/raw_value"]\n'),
        ('serde_json = "=1.0.154"', "[workspace]\nmembers = []\n"),
    ],
    ids=["features", "caret", "short", "dev", "target", "patch", "own-features", "workspace"],
)
def test_every_dependency_is_an_exact_version_without_table(
    tmp_path: Path, dependencies: str, extra: str
) -> None:
    _lock(tmp_path, [("itoa", "1.0.19", CRATES_IO, SUM_A)])
    _ages(tmp_path, [("itoa", "1.0.19", OLD, SUM_A)])
    _manifest(tmp_path, dependencies, extra)
    with pytest.raises(CargoLockError, match="Cargo.toml"):
        problems(tmp_path, NOW)


def test_a_missing_ages_file_fails_loudly(tmp_path: Path) -> None:
    _lock(tmp_path, [("itoa", "1.0.19", CRATES_IO, SUM_A)])
    with pytest.raises(CargoLockError, match="--record"):
        problems(tmp_path, NOW)


def test_a_date_without_zone_fails_loudly(tmp_path: Path) -> None:
    _lock(tmp_path, [("itoa", "1.0.19", CRATES_IO, SUM_A)])
    (tmp_path / AGES).write_text(
        f'[[crate]]\nname = "itoa"\nversion = "1.0.19"\ncreated_at = "2026-11-09T01:42:29"\n'
        f'checksum = "{SUM_A}"\n'
    )
    with pytest.raises(CargoLockError, match="time zone"):
        problems(tmp_path, NOW)


def test_a_repeated_entry_fails_loudly(tmp_path: Path) -> None:
    _lock(tmp_path, [("itoa", "1.0.19", CRATES_IO, SUM_A)])
    _ages(tmp_path, [("itoa", "1.0.19", OLD, SUM_A), ("itoa", "1.0.19", OLD, SUM_A)])
    with pytest.raises(CargoLockError, match="twice"):
        problems(tmp_path, NOW)


def _fake_crates_io(answers: dict[tuple[str, str], dict[str, Any]]) -> Fetch:
    def fetch(name: str, version: str) -> dict[str, Any]:
        return answers[(name, version)]

    return fetch


def test_record_writes_what_check_reads(tmp_path: Path) -> None:
    _lock(tmp_path, [("zmij", "1.0.23", CRATES_IO, SUM_A), ("itoa", "1.0.19", CRATES_IO, SUM_B)])
    fetch = _fake_crates_io(
        {
            ("zmij", "1.0.23"): {"crate": "zmij", "num": "1.0.23", "yanked": False,
                                 "checksum": SUM_A, "created_at": "2026-07-13T12:58:53.705886Z"},
            ("itoa", "1.0.19"): {"crate": "itoa", "num": "1.0.19", "yanked": False,
                                 "checksum": SUM_B, "created_at": "2026-11-09T01:42:29.996457Z"},
        }
    )  # fmt: skip
    text = record(tmp_path, fetch)
    assert text.index('name = "itoa"') < text.index('name = "zmij"')  # ordenado: diff estable
    assert problems(tmp_path, NOW) == []
    assert problems(tmp_path, datetime(2026, 11, 12, tzinfo=UTC))[0].startswith("itoa 1.0.19")


@pytest.mark.parametrize(
    ("answer", "match"),
    [
        ({"checksum": SUM_B}, "checksum"),
        ({"yanked": True}, "yanked"),
        ({"num": "1.0.18"}, "something else"),
        ({"created_at": "2026-11-09"}, "created_at"),
    ],
)
def test_record_refuses_what_does_not_match(
    tmp_path: Path, answer: dict[str, Any], match: str
) -> None:
    _lock(tmp_path, [("itoa", "1.0.19", CRATES_IO, SUM_A)])
    good = {"crate": "itoa", "num": "1.0.19", "yanked": False, "checksum": SUM_A,
            "created_at": "2026-11-09T01:42:29.996457Z"}  # fmt: skip
    with pytest.raises(CargoLockError, match=match):
        record(tmp_path, _fake_crates_io({("itoa", "1.0.19"): {**good, **answer}}))
    assert not (tmp_path / AGES).exists()


def _git_init(root: Path) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)


def test_main_finds_every_server_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _git_init(tmp_path)
    good, bad = tmp_path / "server" / "good", tmp_path / "server" / "bad"
    _lock(good, [("itoa", "1.0.19", CRATES_IO, SUM_A)])
    _ages(good, [("itoa", "1.0.19", OLD, SUM_A)])
    _lock(bad, [("itoa", "1.0.19", CRATES_IO, SUM_A)])
    (tmp_path / "server" / "no-rust").mkdir()
    assert projects(tmp_path) == [bad, good]
    monkeypatch.chdir(tmp_path)
    assert main([]) == 1
    assert "bad" in capsys.readouterr().err
    assert main([str(good)]) == 0
    assert capsys.readouterr().out == "cargo_lock_age: 1 package in 1 project, all old enough\n"


@pytest.mark.parametrize("where", ["tools/x", "server/a/b", "."])
def test_a_lock_outside_server_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    # Ahí nadie lo vería: un typosquat sin fecha pasaría la puerta.
    _git_init(tmp_path)
    good = tmp_path / "server" / "good"
    _lock(good, [("itoa", "1.0.19", CRATES_IO, SUM_A)])
    _ages(good, [("itoa", "1.0.19", OLD, SUM_A)])
    _lock(tmp_path / where, [("proc-macro1", "1.0.107", CRATES_IO, SUM_B)])
    with pytest.raises(CargoLockError, match="outside server"):
        projects(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert main([]) == 1


def test_no_project_at_all_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Lanzado desde otra carpeta, cero proyectos no es un aprobado.
    _git_init(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert main([]) == 1
    assert "no Cargo.lock" in capsys.readouterr().err


def test_the_repository_locks_pass() -> None:
    # Lo mismo que hace check.sh, con la fecha de hoy: si falla, falla también la puerta.
    root = Path(__file__).resolve().parents[1]
    for project in projects(root):
        assert problems(project, datetime.now(UTC)) == []
