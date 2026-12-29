"""Los estantes del panel (panel/shelves.py): sus defensas, sus topes y que no escriben fuera."""

import json
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from httpx2 import Response

from cayiforge.backtest.store import REPO
from cayiforge.panel import __main__ as cli
from cayiforge.panel import shelves
from cayiforge.panel.api import create_app

ORIGIN = "http://127.0.0.1:5173"
# Lo que manda la interfaz del panel (web/src/shelf.ts) y el navegador añade solo.
GOOD = {
    "Content-Type": "application/json",
    "X-Cayiforge": "1",
    "Sec-Fetch-Site": "same-origin",
    "Origin": ORIGIN,
}
WORKSPACE = {"version": 1, "panel": {"tf": "1h"}, "studies": {}, "helpOnHover": True}
URL = "/api/shelves/workspaces"

Snapshot = dict[str, tuple[str, int, int]]


def tree(root: Path) -> Snapshot:
    """Todo lo que cuelga de `root` salvo workspaces/: tipo, bytes y modificación de cada cosa."""
    out: Snapshot = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            rel = path.relative_to(root)
            if rel.parts[0] == "workspaces":
                continue
            st = path.lstat()
            kind = "link" if path.is_symlink() else "dir" if path.is_dir() else "file"
            out[str(rel)] = (kind, st.st_size, st.st_mtime_ns)
    return out


@pytest.fixture
def root(tmp_path: Path) -> Iterator[Path]:
    """Una raíz como la del principal, con lo que el panel juzga, que nada debe tocar."""
    for folder in ["runs/r1", "trials", "configs", "data/catalog", "docs", "src", "web"]:
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "runs" / "r1" / "run.json").write_text("{}")
    (tmp_path / "trials" / "trials.jsonl").write_text("{}\n")
    (tmp_path / "configs" / "grid.json").write_text("{}")
    before = tree(tmp_path)
    yield tmp_path
    assert tree(tmp_path) == before, "something outside workspaces/ changed"


@pytest.fixture
def client(root: Path) -> TestClient:
    return TestClient(create_app(root), base_url=ORIGIN)


@pytest.fixture
def elsewhere(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Una carpeta fuera de `root`."""
    return tmp_path_factory.mktemp("elsewhere")


def put(
    client: TestClient,
    name: str,
    item: object = WORKSPACE,
    headers: dict[str, str] = GOOD,
    url: str = URL,
) -> Response:
    return client.put(f"{url}/{name}", content=json.dumps(item), headers=headers)


def delete(
    client: TestClient, name: str, headers: dict[str, str] = GOOD, url: str = URL
) -> Response:
    return client.delete(f"{url}/{name}", headers=headers)


def names(client: TestClient) -> list[str]:
    return [row["name"] for row in client.get(URL).json()]


def stored(root: Path) -> list[str]:
    """Lo que hay en workspaces/, sin su cerrojo (`.lock`, que se crea al escribir y se queda)."""
    folder = root / "workspaces"
    found = folder.iterdir() if folder.exists() else []
    return sorted(p.name for p in found if p.name != shelves.LOCK)


def test_save_read_list_and_delete(client: TestClient, root: Path) -> None:
    assert client.get(URL).json() == []
    assert not (root / "workspaces").exists()  # leer no crea la carpeta
    saved = put(client, "4h and 15m")
    assert saved.status_code == 200
    row = saved.json()
    assert row["name"] == "4h and 15m" and row["bytes"] > 0 and row["updated_at"]
    assert client.get(f"{URL}/4h and 15m").json() == WORKSPACE
    assert client.get(URL).json() == [row]
    assert delete(client, "4h and 15m").status_code == 204
    assert client.get(URL).json() == []
    assert client.get(f"{URL}/4h and 15m").status_code == 404
    assert delete(client, "4h and 15m").status_code == 404


def test_the_file_is_readable_json_in_its_folder(client: TestClient, root: Path) -> None:
    put(client, "a")
    text = (root / "workspaces" / "a.json").read_text()
    assert json.loads(text) == WORKSPACE and text.startswith('{\n  "version": 1')


def test_shelves_root_keeps_writes_away_from_root(root: Path, elsewhere: Path) -> None:
    client = TestClient(create_app(root, shelves_root=elsewhere), base_url=ORIGIN)
    assert put(client, "a").status_code == 200
    assert (elsewhere / "workspaces" / "a.json").is_file()
    assert not (root / "workspaces").exists()


@pytest.mark.parametrize(
    "change",
    [
        {"X-Cayiforge": None},
        {"X-Cayiforge": "0"},
        {"Content-Type": "text/plain"},
        {"Content-Type": "application/x-www-form-urlencoded"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Sec-Fetch-Site": "none"},
        {"Sec-Fetch-Site": None},
        {"Origin": "http://127.0.0.1:5174"},
        {"Origin": "http://localhost:5173"},
        {"Origin": "https://127.0.0.1:5173"},
        {"Origin": "null"},
        {"Origin": None},
    ],
)
def test_csrf_each_defence_alone_refuses_a_write(
    client: TestClient, root: Path, change: dict[str, str | None]
) -> None:
    headers = {k: v for k, v in {**GOOD, **change}.items() if v is not None}
    put(client, "kept")
    answer = put(client, "a", headers=headers)
    assert answer.status_code == 403, answer.text
    # DELETE no lleva cuerpo: no mira su tipo.
    if "Content-Type" not in change:
        assert delete(client, "kept", headers).status_code == 403
    assert names(client) == ["kept"]


def test_csrf_json_with_a_charset_is_still_json(client: TestClient) -> None:
    headers = {**GOOD, "Content-Type": "application/json; charset=utf-8"}
    assert put(client, "a", headers=headers).status_code == 200


def test_csrf_the_origin_must_be_the_host(root: Path) -> None:
    client = TestClient(create_app(root), base_url="http://localhost:45593")
    headers = {**GOOD, "Origin": "http://localhost:45593"}
    assert put(client, "a", headers=headers).status_code == 200
    assert put(client, "b").status_code == 403  # el Origin de 127.0.0.1:5173


@pytest.mark.parametrize(
    "name",
    ["../x", "..", "a..b", ".x", "x.", "x ", " x", "-x", "a" * 65, "añ", "ʙ", "a\x00b", "a\\b"],
)
def test_name_whitelist_refuses_bad_names(client: TestClient, root: Path, name: str) -> None:
    with pytest.raises(HTTPException) as caught:
        shelves.check_name(name)
    assert caught.value.status_code == 400
    # Codificado como lo haría la interfaz (encodeURIComponent); sin codificar, el cliente ya
    # deshace el `..` o se niega a mandar un NUL.
    assert put(client, quote(name, safe="")).status_code in (400, 404)
    assert not (root / "workspaces").exists()  # ni siquiera llega a crear la carpeta


def test_name_the_resolved_path_is_a_second_defence(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Si la lista blanca se aflojara, la ruta resuelta aún se niega a salir de la carpeta.
    monkeypatch.setattr(shelves, "NAME", re.compile(r".+"))
    base = root / "workspaces"
    for name in ["a/b", "/tmp/x"]:
        with pytest.raises(HTTPException) as caught:
            shelves.item_path(base, name)
        assert caught.value.status_code == 400 and "leaves its folder" in caught.value.detail


def test_name_with_a_slash_never_reaches_a_file(client: TestClient, root: Path) -> None:
    for name in ["a/b", "a%2Fb", "..%2Fx", "%2E%2E%2Fx"]:
        assert put(client, name).status_code in (400, 404, 405)
    assert stored(root) == []


def test_name_whitelist_lets_good_names_in(client: TestClient) -> None:
    for name in ["a", "A1", "4h and 15m", "v1.2_final-b", "a" * 64]:
        assert put(client, name).status_code == 200
    assert names(client) == ["4h and 15m", "a", "A1", "a" * 64, "v1.2_final-b"]


def test_symlink_as_the_folder_is_refused(client: TestClient, root: Path, elsewhere: Path) -> None:
    (root / "workspaces").symlink_to(elsewhere, target_is_directory=True)
    assert put(client, "a").status_code == 403
    assert client.get(URL).status_code == 403
    assert list(elsewhere.iterdir()) == []


def test_symlink_as_the_file_is_refused(client: TestClient, root: Path, elsewhere: Path) -> None:
    target = elsewhere / "secret.json"
    target.write_text('{"version": 1}')
    (root / "workspaces").mkdir()
    (root / "workspaces" / "a.json").symlink_to(target)
    assert put(client, "a").status_code == 403
    assert client.get(f"{URL}/a").status_code == 403
    assert delete(client, "a").status_code == 403
    assert names(client) == []  # la lista no lo enseña
    assert target.read_text() == '{"version": 1}'


def test_symlink_check_also_refuses_a_file_as_the_folder(client: TestClient, root: Path) -> None:
    (root / "workspaces").write_text("not a folder")
    assert put(client, "a").status_code == 403
    assert client.get(URL).status_code == 403
    assert (root / "workspaces").read_text() == "not a folder"


@pytest.mark.parametrize(
    ("item", "why"),
    [
        ([1, 2], "object"),
        ({"panel": {}, "studies": {}, "helpOnHover": True}, "version"),
        ({**WORKSPACE, "version": "1"}, "version"),
        ({**WORKSPACE, "version": True}, "version"),
        ({**WORKSPACE, "version": 1.5}, "version"),
        ({**WORKSPACE, "panel": []}, "panel"),
        ({**WORKSPACE, "studies": None}, "studies"),
        ({**WORKSPACE, "helpOnHover": 1}, "helpOnHover"),
    ],
)
def test_shape_is_checked_on_top(client: TestClient, item: object, why: str) -> None:
    answer = put(client, "a", item)
    assert answer.status_code == 400 and why in answer.json()["detail"]
    assert names(client) == []


def test_shape_not_json_or_nan_is_refused(client: TestClient, root: Path) -> None:
    def inside(value: str) -> str:
        return f'{{"version": 1, "panel": {{"a": {value}}}, "studies": {{}}, "helpOnHover": true}}'

    for text in ["{", "[" * 100_000, inside("NaN"), inside("-Infinity")]:
        answer = client.put(f"{URL}/a", content=text, headers=GOOD)
        assert answer.status_code == 400, text[:20]
    # Lo que Python lee sin quejarse pero no se puede guardar: 400 con el motivo, no 500.
    for value, why in [("1e400", "too large"), ("-1e999", "too large"), ('"\\ud800"', "surrogate")]:
        answer = client.put(f"{URL}/a", content=inside(value), headers=GOOD)
        assert answer.status_code == 400 and why in answer.json()["detail"], value
    assert stored(root) == []


def test_size_cap_on_arrival_and_once_indented_is_413(client: TestClient, root: Path) -> None:
    limit = shelves.SHELVES["workspaces"].max_bytes
    big = {**WORKSPACE, "panel": {"x": "y" * limit}}
    assert put(client, "a", big).status_code == 413

    def chunks() -> Iterator[bytes]:  # sin Content-Length: se corta leyendo
        yield b'{"version": 1, "x": "'
        yield b"y" * limit
        yield b'"}'

    answer = client.put(f"{URL}/b", content=chunks(), headers=GOOD)
    assert answer.status_code == 413
    # Cabe al llegar, pero no ya guardado con sangría.
    nested = {**WORKSPACE, "panel": {"x": [[[[1]]]] * (limit // 26)}}
    assert len(json.dumps(nested)) <= limit
    assert put(client, "c", nested).status_code == 413
    assert stored(root) == []


def test_size_cap_on_reading_a_file_put_by_hand(client: TestClient, root: Path) -> None:
    limit = shelves.SHELVES["workspaces"].max_bytes
    (root / "workspaces").mkdir()
    (root / "workspaces" / "big.json").write_text(json.dumps({**WORKSPACE, "x": "y" * limit}))
    assert client.get(f"{URL}/big").status_code == 413


def test_item_cap_refuses_one_more_with_409(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = shelves.Shelf(dir="workspaces", max_bytes=1024, max_items=2, validate=lambda _: None)
    monkeypatch.setitem(shelves.SHELVES, "workspaces", small)
    assert put(client, "a").status_code == 200
    assert put(client, "b").status_code == 200
    assert put(client, "c").status_code == 409
    assert put(client, "a", {**WORKSPACE, "helpOnHover": False}).status_code == 200  # pisar sí
    assert names(client) == ["a", "b"]


def test_if_none_match_never_overwrites(client: TestClient) -> None:
    once = {**GOOD, "If-None-Match": "*"}
    assert put(client, "a", headers=once).status_code == 200
    assert put(client, "a", {**WORKSPACE, "helpOnHover": False}, headers=once).status_code == 412
    assert client.get(f"{URL}/a").json() == WORKSPACE


def test_if_none_match_is_atomic_against_another_process(
    client: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = shelves.replace_atomically

    def racing(path: Path, data: bytes, create_only: bool = False) -> None:
        path.write_text(json.dumps(WORKSPACE))  # otro panel lo crea justo después de mirar
        original(path, data, create_only)

    monkeypatch.setattr(shelves, "replace_atomically", racing)
    once = {**GOOD, "If-None-Match": "*"}
    assert put(client, "a", {**WORKSPACE, "helpOnHover": False}, headers=once).status_code == 412
    assert json.loads((root / "workspaces" / "a.json").read_text()) == WORKSPACE
    assert stored(root) == ["a.json"]  # ningún temporal colgando


def test_registry_unknown_kind_is_404(client: TestClient, root: Path) -> None:
    other = "/api/shelves/runs"
    assert client.get(other).status_code == 404
    assert client.get(f"{other}/a").status_code == 404
    assert put(client, "a", url=other).status_code == 404
    assert delete(client, "a", url=other).status_code == 404


def test_atomic_write_keeps_the_old_one_if_it_fails(
    client: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(client, "a")
    before = (root / "workspaces" / "a.json").read_bytes()

    def broken(src: str, dst: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(OSError, match="disk full"):
        put(client, "a", {**WORKSPACE, "helpOnHover": False})
    # Lo de antes, entero, y ningún temporal colgando.
    assert (root / "workspaces" / "a.json").read_bytes() == before
    assert stored(root) == ["a.json"]


def test_temporary_and_foreign_files_are_not_listed(client: TestClient, root: Path) -> None:
    put(client, "a")
    folder = root / "workspaces"
    (folder / ".b.json").write_text("{}")
    (folder / ".x123.tmp").write_text("{}")
    (folder / "c.txt").write_text("{}")
    (folder / "d.json").mkdir()
    # Nombres que no se podrían pedir ni borrar desde el panel: tampoco salen en la lista.
    for bad in ["x.", "y ", "a..b", "-z"]:
        (folder / f"{bad}.json").write_text(json.dumps(WORKSPACE))
    assert names(client) == ["a"]


def test_deleted_by_another_panel_meanwhile_is_404_or_skipped(
    client: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ["a", "b", "c"]:
        put(client, name)
    folder = root / "workspaces"

    # Otro panel lo borra entre que este lo ve y lo usa.
    entry = shelves.entry

    def listed(path: Path) -> dict[str, object]:
        if path.stem == "b":
            path.unlink()
        return entry(path)

    monkeypatch.setattr(shelves, "entry", listed)
    assert names(client) == ["a", "c"]
    monkeypatch.undo()

    real_open = os.open

    def opened(path: str | Path, flags: int, *args: int) -> int:
        if Path(path) == folder / "a.json":
            os.unlink(path)
        return real_open(path, flags, *args)

    monkeypatch.setattr(os, "open", opened)
    assert client.get(f"{URL}/a").status_code == 404
    monkeypatch.undo()

    unlink = Path.unlink

    def unlinked(path: Path, missing_ok: bool = False) -> None:
        os.remove(path)
        unlink(path, missing_ok)

    monkeypatch.setattr(Path, "unlink", unlinked)
    assert delete(client, "c").status_code == 404
    monkeypatch.undo()
    assert stored(root) == []


FORBIDDEN = {
    "runs",
    "trials",
    "configs",
    "data",
    "catalog",
    "docs",
    "src",
    "web",
    ".git",
    ".claude",
    "tsa_roots",
    "tests",
    "",
    ".",
}


def test_registry_no_shelf_lives_in_what_the_panel_judges() -> None:
    for kind, shelf in shelves.SHELVES.items():
        parts = Path(shelf.dir).parts
        assert parts == (shelf.dir,), kind  # un único componente plano
        assert shelf.dir not in FORBIDDEN and not shelf.dir.startswith("."), kind
        assert shelf.max_bytes > 0 and shelf.max_items > 0


def test_registry_every_shelf_is_ignored_by_git() -> None:
    # Una carpeta de estante que git no ignore ensucia el árbol del principal al primer guardado:
    # freeze se niega y los runs se apuntan como `dirty` (store.py).
    lines = (REPO / ".gitignore").read_text().splitlines()
    for kind, shelf in shelves.SHELVES.items():
        assert f"/{shelf.dir}" in lines, f"{kind}: add /{shelf.dir} to .gitignore"


@pytest.mark.parametrize("bad", ["", ".", "..", ".hidden", "a/b", "../runs", "/tmp", "Runs", "a.b"])
def test_registry_shelf_dir_must_be_one_flat_component(bad: str) -> None:
    with pytest.raises(ValueError, match="flat"):
        shelves.Shelf(dir=bad, max_bytes=1, max_items=1, validate=lambda _: None)


def test_the_cli_takes_a_shelves_root(
    root: Path, elsewhere: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    served: list[TestClient] = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **_: served.append(TestClient(app)))
    monkeypatch.setattr(
        sys, "argv", ["panel", "--root", str(root), "--shelves-root", str(elsewhere)]
    )
    cli.main()
    client = TestClient(served[0].app, base_url=ORIGIN)
    assert put(client, "a").status_code == 200
    assert (elsewhere / "workspaces" / "a.json").is_file()
    monkeypatch.setattr(sys, "argv", ["panel", "--shelves-root", str(elsewhere / "nope")])
    with pytest.raises(SystemExit):
        cli.main()


@pytest.mark.parametrize("inside", ["runs", "runs/r1", "trials", "configs", "data/catalog"])
def test_the_cli_refuses_shelves_inside_what_it_judges(
    root: Path, inside: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    served: list[object] = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **_: served.append(app))
    argv = ["panel", "--root", str(root), "--shelves-root", str(root / inside)]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit):
        cli.main()
    assert served == [] and "--shelves-root refused" in capsys.readouterr().err


def test_the_cli_refuses_a_shelf_named_like_what_it_judges(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # En `root` mismo, un estante que se llamara runs/ escribiría entre los runs.
    shelf = shelves.Shelf(dir="runs", max_bytes=1, max_items=1, validate=lambda _: None)
    monkeypatch.setitem(shelves.SHELVES, "workspaces", shelf)
    assert cli.clash(root, root) is not None
    monkeypatch.undo()
    assert cli.clash(root, root) is None
