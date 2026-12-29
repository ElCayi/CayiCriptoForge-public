from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lock_age import LockFormatError, parse_window, too_new

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


def _project(tmp_path: Path, uv: str, packages: list[tuple[str, datetime]]) -> Path:
    (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "x"\n\n[tool.uv]\n{uv}\n')
    lock = ['version = 1\nrevision = 3\n\n[[package]]\nname = "x"\nsource = { editable = "." }\n']
    for name, uploaded in packages:
        stamp = uploaded.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        lock.append(
            f'[[package]]\nname = "{name}"\nversion = "1.0"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
            f'sdist = {{ url = "u", hash = "h", size = 1, upload-time = "{stamp}" }}\n'
            f'wheels = [{{ url = "w", hash = "h", size = 1, upload-time = "{stamp}" }}]\n'
        )
    (tmp_path / "uv.lock").write_text("\n".join(lock))
    return tmp_path


def test_old_enough_passes(tmp_path: Path) -> None:
    root = _project(tmp_path, 'exclude-newer = "1 week"', [("a", NOW - timedelta(days=30))])
    assert too_new(root, NOW) == []


def test_two_days_old_fails(tmp_path: Path) -> None:
    root = _project(
        tmp_path,
        'exclude-newer = "1 week"',
        [("a", NOW - timedelta(days=30)), ("b", NOW - timedelta(days=2))],
    )
    assert [line.split(":")[0] for line in too_new(root, NOW)] == ["b 1.0"]


def test_named_exception_is_skipped(tmp_path: Path) -> None:
    root = _project(
        tmp_path,
        'exclude-newer = "1 week"\nexclude-newer-package = { B_pkg = false }',
        [("b-pkg", NOW - timedelta(days=2))],
    )
    assert too_new(root, NOW) == []


def test_dated_exception_fails_loudly(tmp_path: Path) -> None:
    root = _project(
        tmp_path,
        'exclude-newer = "1 week"\nexclude-newer-package = { b = "2026-11-09T00:00:00Z" }',
        [("b", NOW - timedelta(days=2))],
    )
    with pytest.raises(LockFormatError, match="only false"):
        too_new(root, NOW)


def test_other_registry_fails_loudly(tmp_path: Path) -> None:
    root = _project(tmp_path, 'exclude-newer = "1 week"', [("a", NOW - timedelta(days=30))])
    lock = root / "uv.lock"
    lock.write_text(lock.read_text().replace("pypi.org", "evil.example"))
    with pytest.raises(LockFormatError, match="expected registry"):
        too_new(root, NOW)


def test_missing_upload_time_fails_loudly(tmp_path: Path) -> None:
    root = _project(tmp_path, 'exclude-newer = "1 week"', [("a", NOW - timedelta(days=30))])
    lock = root / "uv.lock"
    lock.write_text(lock.read_text().replace(", upload-time", ", uploaded"))
    with pytest.raises(LockFormatError, match="upload-time"):
        too_new(root, NOW)


def test_without_window_fails_loudly(tmp_path: Path) -> None:
    root = _project(tmp_path, 'default-groups = ["dev"]', [])
    with pytest.raises(LockFormatError, match="exclude-newer"):
        too_new(root, NOW)


@pytest.mark.parametrize(
    ("value", "days"), [("1 week", 7), ("7 days", 7), ("168 hours", 7), ("P7D", 7), ("P1W", 7)]
)
def test_parse_window(value: str, days: int) -> None:
    assert parse_window(value) == timedelta(days=days)


@pytest.mark.parametrize("value", ["2026-11-01", "1 month", "P", ""])
def test_parse_window_rejects(value: str) -> None:
    with pytest.raises(LockFormatError):
        parse_window(value)
