"""Los dibujos del panel (panel/drawings.py) y el "cambiado en otro sitio" (Pis1)."""

import json
import re
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from cayiforge.backtest.store import REPO
from cayiforge.panel import drawings, shelves
from cayiforge.panel.api import create_app

ORIGIN = "http://127.0.0.1:5173"
GOOD = {
    "Content-Type": "application/json",
    "X-Cayiforge": "1",
    "Sec-Fetch-Site": "same-origin",
    "Origin": ORIGIN,
}
SPACE = "0b6f3b9e-5d8e-4a35-9a51-0c6d1f0e7a11"
INSTRUMENT = "BTCUSDT-PERP.BINANCE"
URL = f"/api/drawings/{SPACE}/{INSTRUMENT}"
WORKSPACE = {"version": 2, "panel": {"tf": "1h"}, "studies": {}, "helpOnHover": True}


def trend(id: str = "d1", price: float = 100.0, **more: object) -> dict[str, Any]:
    """Una línea de tendencia de dos puntos, en ms UTC."""
    points = [{"t": 1_700_000_000_000, "price": price}, {"t": 1_700_003_600_000, "price": 110}]
    return {"id": id, "tool": "trend-line", "points": points, "style": {"color": "#5b9dff"}, **more}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """La raíz de los estantes, vacía."""
    return tmp_path


@pytest.fixture
def client(root: Path) -> Iterator[TestClient]:
    """El panel sobre `root`, con la cabecera Host del propio panel."""
    with TestClient(create_app(root), base_url=ORIGIN) as c:
        yield c


def change(client: TestClient, body: dict[str, Any], url: str = URL) -> Response:
    """Manda un cambio como la interfaz."""
    return client.post(url, content=json.dumps(body), headers=GOOD)


def create(client: TestClient, d: dict[str, Any], url: str = URL) -> str:
    """Crea `d` y da su huella."""
    r = change(
        client, {"cause": "edit", "changes": [{"id": d["id"], "base": None, "drawing": d}]}, url
    )
    assert r.status_code == 200, r.text
    return r.json()["drawings"][d["id"]]


# Pis1 en los espacios de trabajo.


def test_a_workspace_is_read_with_its_fingerprint_and_saved_only_if_unchanged(
    client: TestClient,
) -> None:
    url = "/api/shelves/workspaces/grid"
    first = client.put(url, content=json.dumps(WORKSPACE), headers=GOOD)
    tag = first.headers["etag"]
    assert client.get(url).headers["etag"] == tag
    other = {**WORKSPACE, "helpOnHover": False}
    # Otra pestaña guarda con la huella que leyó: vale, y la huella cambia.
    second = client.put(url, content=json.dumps(other), headers={**GOOD, "If-Match": tag})
    assert second.status_code == 200 and second.headers["etag"] != tag
    # Esta, con la huella vieja: 412 "cambiado en otro sitio", y no pisa.
    stale = client.put(url, content=json.dumps(WORKSPACE), headers={**GOOD, "If-Match": tag})
    assert stale.status_code == 412
    assert stale.headers[shelves.REASON] == "changed-elsewhere"
    assert client.get(url).json() == other
    # El de "ya existe" es otro motivo.
    taken = client.put(url, content=json.dumps(WORKSPACE), headers={**GOOD, "If-None-Match": "*"})
    assert taken.status_code == 412 and taken.headers[shelves.REASON] == "exists"
    # Borrar con la huella vieja tampoco; con la buena, sí.
    assert client.delete(url, headers={**GOOD, "If-Match": tag}).status_code == 412
    good = second.headers["etag"]
    assert client.delete(url, headers={**GOOD, "If-Match": good}).status_code == 204
    # Uno que otro borró: con If-Match, 412 (no se crea de nuevo en silencio).
    gone = client.put(url, content=json.dumps(WORKSPACE), headers={**GOOD, "If-Match": good})
    assert gone.status_code == 412 and gone.headers[shelves.REASON] == "changed-elsewhere"


def test_a_workspace_id_is_a_uuid_and_a_workspace_never_carries_drawings(
    client: TestClient,
) -> None:
    url = "/api/shelves/workspaces/grid"
    ok = client.put(url, content=json.dumps({**WORKSPACE, "id": SPACE}), headers=GOOD)
    assert ok.status_code == 200
    bad = client.put(url, content=json.dumps({**WORKSPACE, "id": "../x"}), headers=GOOD)
    assert bad.status_code == 400
    carried = {**WORKSPACE, "drawings": {"version": 1, "instruments": {}}}
    assert client.put(url, content=json.dumps(carried), headers=GOOD).status_code == 400


def test_the_lock_waits_for_another_process(root: Path) -> None:
    """Con el cerrojo en otro proceso (otro panel), esta escritura espera a que lo suelte."""
    shelf = shelves.SHELVES["workspaces"]
    base = root / "workspaces"
    base.mkdir()
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys, time\n"
            f"fd = os.open({str(base / shelves.LOCK)!r}, os.O_RDWR | os.O_CREAT)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('held', flush=True)\n"
            "sys.stdin.readline()\n",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        done = threading.Event()

        def save() -> None:
            shelves.write(root, shelf, "a", json.dumps(WORKSPACE).encode())
            done.set()

        thread = threading.Thread(target=save)
        thread.start()
        assert not done.wait(0.4), "it wrote while another process held the lock"
        assert holder.stdin is not None
        holder.stdin.write("\n")
        holder.stdin.flush()
        assert done.wait(5)
        thread.join()
    finally:
        holder.kill()
        holder.wait()


def test_two_threads_with_the_same_base_one_wins(root: Path) -> None:
    """Dos hilos con la misma huella a la vez: uno gana y el otro recibe 412, nunca los dos."""
    store = drawings.Store(root)
    status, out = store.change(
        SPACE, INSTRUMENT, {"changes": [{"id": "d1", "base": None, "drawing": trend()}]}, "cayi"
    )
    assert status == 200
    base = out["drawings"]["d1"]
    results: list[int] = []
    gate = threading.Barrier(2)

    def move(price: float) -> None:
        gate.wait()
        body = {"changes": [{"id": "d1", "base": base, "drawing": trend(price=price)}]}
        results.append(store.change(SPACE, INSTRUMENT, body, "cayi")[0])

    threads = [threading.Thread(target=move, args=(p,)) for p in (101.0, 102.0)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [200, 412]


# Los dibujos.


def test_the_drawings_folders_are_ignored_by_git() -> None:
    # Como los estantes (test_panel_shelves): sin esto, el primer trazo ensuciaría el principal.
    lines = (REPO / ".gitignore").read_text().splitlines()
    for folder in (drawings.DRAWINGS.dir, drawings.JOURNAL_DIR):
        assert f"/{folder}" in lines, f"add /{folder} to .gitignore"


def test_create_read_move_and_delete_a_drawing(client: TestClient, root: Path) -> None:
    assert client.get(URL).json()["drawings"] == []
    assert not (root / "drawings").exists()  # leer no crea nada
    fp = create(client, trend())
    got = client.get(URL).json()
    [d] = got["drawings"]
    # El autor y las fechas, del panel; el resto, tal cual.
    assert d["author"] == "cayi" and d["created_at"] == d["updated_at"]
    assert d["points"] == trend()["points"] and d["fingerprint"] == fp and d["supported"]
    moved = change(client, {"changes": [{"id": "d1", "base": fp, "drawing": trend(price=105)}]})
    assert moved.status_code == 200
    [d2] = client.get(URL).json()["drawings"]
    assert d2["points"][0]["price"] == 105 and d2["created_at"] == d["created_at"]
    gone = change(
        client, {"changes": [{"id": "d1", "base": moved.json()["drawings"]["d1"], "drawing": None}]}
    )
    assert gone.status_code == 200 and gone.json()["drawings"] == {"d1": None}
    assert client.get(URL).json()["drawings"] == []


def test_the_author_is_never_what_the_request_says(client: TestClient) -> None:
    """Cv-1: el autor lo pone el panel por la vía de entrada; uno que lo mande, 400."""
    sneaky = trend(author="agent")
    r = change(client, {"changes": [{"id": "d1", "base": None, "drawing": sneaky}]})
    assert r.status_code == 400 and "author" in r.json()["detail"]


def test_changed_elsewhere_applies_nothing_and_says_how_it_is_now(client: TestClient) -> None:
    fp1 = create(client, trend("d1"))
    create(client, trend("d2"))
    # Otra pestaña mueve d1.
    other = change(client, {"changes": [{"id": "d1", "base": fp1, "drawing": trend("d1", 120)}]})
    assert other.status_code == 200
    # Esta, que vio d1 como estaba, mueve d1 y borra d2 en la misma petición.
    mine = change(
        client,
        {
            "changes": [
                {"id": "d1", "base": fp1, "drawing": trend("d1", 90)},
                {
                    "id": "d2",
                    "base": client.get(URL).json()["drawings"][1]["fingerprint"],
                    "drawing": None,
                },
            ]
        },
    )
    assert mine.status_code == 412 and mine.headers[shelves.REASON] == "changed-elsewhere"
    [conflict] = mine.json()["conflicts"]
    assert conflict["id"] == "d1" and conflict["current"]["points"][0]["price"] == 120
    # Nada aplicado: d2 sigue.
    assert [d["id"] for d in client.get(URL).json()["drawings"]] == ["d1", "d2"]
    # Crear uno que otro ya creó con ese id también choca.
    again = change(client, {"changes": [{"id": "d2", "base": None, "drawing": trend("d2")}]})
    assert again.status_code == 412


def test_order_unknown_tools_and_instruments(client: TestClient) -> None:
    create(client, trend("a"))
    create(client, {**trend("b"), "tool": "gann-fan"})
    create(client, trend("c"))
    got = client.get(URL).json()
    # El orden de pintar es el de creación; el que el panel no sabe pintar se guarda igual.
    assert [d["id"] for d in got["drawings"]] == ["a", "b", "c"]
    assert [d["supported"] for d in got["drawings"]] == [True, False, True]
    assert got["unsupported"] == 1
    # Otro instrumento, otra sección: una línea de Binance nunca sale en Hyperliquid (Dib3).
    hl = f"/api/drawings/{SPACE}/BTC-USD-PERP.HYPERLIQUID"
    assert client.get(hl).json()["drawings"] == []
    create(client, trend("z"), hl)
    everything = client.get(f"/api/drawings/{SPACE}").json()
    assert everything["count"] == 4
    assert sorted(everything["instruments"]) == ["BTC-USD-PERP.HYPERLIQUID", INSTRUMENT]
    # Otro espacio, otros dibujos.
    assert client.get("/api/drawings/scratch").json()["count"] == 0


@pytest.mark.parametrize(
    ("url", "status"),
    [
        ("/api/drawings/notaspace/BTCUSDT-PERP.BINANCE", 400),
        ("/api/drawings/scratch/..%2Fx", 400),
        ("/api/drawings/SCRATCH/x", 400),
    ],
)
def test_bad_spaces_and_instruments(client: TestClient, url: str, status: int) -> None:
    assert client.get(url).status_code in (status, 404)


@pytest.mark.parametrize(
    "drawing",
    [
        {**trend(), "points": []},
        {**trend(), "points": [{"t": 1.5, "price": 1}]},
        {**trend(), "points": [{"t": 1, "price": "1"}]},
        {**trend(), "points": [{"t": 1, "price": 1, "x": 0}]},
        {**trend(), "style": None},
        {**trend(), "locked": "yes"},
        {**trend(), "tool": "../x"},
        {**trend(), "id": "a b"},
        {**trend(), "text": "x" * 10_001},
        {**trend(), "position": 10},
    ],
)
def test_bad_drawings_are_refused(client: TestClient, drawing: dict[str, Any]) -> None:
    r = change(client, {"changes": [{"id": drawing["id"], "base": None, "drawing": drawing}]})
    assert r.status_code == 400


def test_writes_need_the_panel_page(client: TestClient) -> None:
    body = json.dumps({"changes": [{"id": "d1", "base": None, "drawing": trend()}]})
    for missing in ["X-Cayiforge", "Origin", "Sec-Fetch-Site"]:
        headers = {k: v for k, v in GOOD.items() if k != missing}
        assert client.post(URL, content=body, headers=headers).status_code == 403
    form = {**GOOD, "Content-Type": "text/plain"}
    assert client.post(URL, content=body, headers=form).status_code == 403
    assert (
        client.delete(f"/api/drawings/{SPACE}", headers={**GOOD, "If-Match": '"x"'}).status_code
        == 412
    )


def test_joins_are_saved_with_the_drawings(client: TestClient) -> None:
    empty = client.get(URL).json()
    r = change(
        client,
        {
            "changes": [],
            "joins": {"base": empty["joins_fingerprint"], "value": {"day": [86400, 172800]}},
        },
    )
    assert r.status_code == 200
    got = client.get(URL).json()
    assert got["joins"] == {"day": [86400, 172800]}
    stale = change(
        client, {"changes": [], "joins": {"base": empty["joins_fingerprint"], "value": {}}}
    )
    assert stale.status_code == 412
    assert stale.json()["conflicts"] == [{"id": None, "joins": {"day": [86400, 172800]}}]
    bad = change(client, {"changes": [], "joins": {"base": "", "value": {"hour": [1]}}})
    assert bad.status_code == 400


def test_the_journal_only_grows(client: TestClient, root: Path) -> None:
    fp = create(client, trend())
    change(client, {"cause": "undo", "changes": [{"id": "d1", "base": fp, "drawing": None}]})
    journal = client.get(f"/api/drawings/{SPACE}/journal").json()["entries"]
    assert [(e["op"], e["cause"], e["author"]) for e in journal] == [
        ("create", "edit", "cayi"),
        ("delete", "undo", "cayi"),
    ]
    assert journal[0]["after"] == fp and journal[1]["before"] == fp and journal[1]["after"] is None
    # Un 412 no se apunta.
    change(client, {"changes": [{"id": "d1", "base": "old", "drawing": trend()}]})
    assert len(client.get(f"/api/drawings/{SPACE}/journal").json()["entries"]) == 2
    # Borrar el espacio no borra su diario: se apunta.
    create(client, trend("d2"))
    tag = f'"{client.get(f"/api/drawings/{SPACE}").json()["fingerprint"]}"'
    assert client.delete(f"/api/drawings/{SPACE}", headers=GOOD).status_code == 428
    assert (
        client.delete(f"/api/drawings/{SPACE}", headers={**GOOD, "If-Match": tag}).status_code
        == 204
    )
    entries = client.get(f"/api/drawings/{SPACE}/journal").json()["entries"]
    assert entries[-1]["op"] == "delete-space" and entries[-1]["counts"] == {INSTRUMENT: 1}
    assert client.get(f"/api/drawings/{SPACE}").json()["count"] == 0
    assert (root / "drawings-journal" / f"{SPACE}.jsonl").is_file()


def test_delete_needs_the_fingerprint_of_what_was_seen(client: TestClient) -> None:
    create(client, trend())
    seen = f'"{client.get(f"/api/drawings/{SPACE}").json()["fingerprint"]}"'
    create(client, trend("d2"))  # otra pestaña dibuja entretanto
    r = client.delete(f"/api/drawings/{SPACE}", headers={**GOOD, "If-Match": seen})
    assert r.status_code == 412 and r.headers[shelves.REASON] == "changed-elsewhere"
    assert client.get(f"/api/drawings/{SPACE}").json()["count"] == 2


def test_the_journal_folder_cannot_be_a_symlink(
    client: TestClient, root: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    (root / "drawings-journal").symlink_to(outside)
    r = change(client, {"changes": [{"id": "d1", "base": None, "drawing": trend()}]})
    assert r.status_code == 403
    assert list(outside.iterdir()) == []


def test_many_changes_in_one_request_and_their_limit(client: TestClient) -> None:
    changes = [{"id": f"d{i}", "base": None, "drawing": trend(f"d{i}")} for i in range(50)]
    assert change(client, {"cause": "copy", "changes": changes}).status_code == 200
    assert client.get(URL).json()["drawings"][-1]["id"] == "d49"
    too_many = [{"id": f"e{i}", "base": None, "drawing": trend(f"e{i}")} for i in range(501)]
    assert change(client, {"changes": too_many}).status_code == 400
    start = time.monotonic()
    assert client.get(f"/api/drawings/{SPACE}").json()["count"] == 50
    assert time.monotonic() - start < 2


def test_the_journal_keeps_whole_what_was_deleted(client: TestClient) -> None:
    """Lo borrado se apunta entero (el dibujo y las uniones), para poder reconstruirlo."""
    fp = create(client, trend("d1"))
    stored = client.get(URL).json()["drawings"][0]
    change(client, {"changes": [{"id": "d1", "base": fp, "drawing": None}]})
    create(client, trend("d2", 120))
    joins = client.get(URL).json()["joins_fingerprint"]
    change(client, {"changes": [], "joins": {"base": joins, "value": {"day": [86400]}}})
    space = client.get(f"/api/drawings/{SPACE}").json()
    gone = client.delete(
        f"/api/drawings/{SPACE}", headers={**GOOD, "If-Match": f'"{space["fingerprint"]}"'}
    )
    assert gone.status_code == 204
    entries = client.get(f"/api/drawings/{SPACE}/journal").json()["entries"]
    deleted = next(e for e in entries if e["op"] == "delete")
    keep = {k: v for k, v in stored.items() if k not in ("fingerprint", "supported")}
    assert deleted["previous"] == keep
    whole = entries[-1]
    assert whole["op"] == "delete-space"
    [d2] = whole["content"]["instruments"][INSTRUMENT]["drawings"]
    assert d2["id"] == "d2" and d2["points"][0]["price"] == 120
    assert whole["content"]["instruments"][INSTRUMENT]["joins"] == {"day": [86400]}


def test_a_box_keeps_its_parameters(client: TestClient) -> None:
    """La cuenta, el riesgo, el apalancamiento y la entrada de una caja van en su dibujo."""
    box = {**trend("b1"), "tool": "long-position", "position": {"leverage": 25, "risk": 1}}
    create(client, box)
    [got] = client.get(URL).json()["drawings"]
    assert got["position"] == {"leverage": 25, "risk": 1}


# El diario, antes que el cambio (revisor-29, I1): lo que no se pudo apuntar no se guarda ni se
# borra, y lo apuntado que no se pudo hacer lo dice el diario (`aborted`).


@pytest.fixture
def failing(root: Path) -> Iterator[TestClient]:
    """El panel sobre `root`, que responde 500 a un fallo en vez de lanzarlo en la prueba."""
    with TestClient(create_app(root), base_url=ORIGIN, raise_server_exceptions=False) as c:
        yield c


def break_journal(root: Path) -> None:
    """El diario del espacio deja de poder escribirse (una carpeta en su sitio, como un EIO)."""
    journal = root / "drawings-journal" / f"{SPACE}.jsonl"
    journal.rename(root / "journal-aside.jsonl")
    journal.mkdir()


def test_a_change_that_cannot_be_journaled_is_not_saved(failing: TestClient, root: Path) -> None:
    fp = create(failing, trend())
    on_disk = (root / "drawings" / f"{SPACE}.json").read_bytes()
    break_journal(root)
    r = change(failing, {"changes": [{"id": "d1", "base": fp, "drawing": trend(price=90)}]})
    assert r.status_code == 500
    assert (root / "drawings" / f"{SPACE}.json").read_bytes() == on_disk


def test_a_space_whose_deletion_cannot_be_journaled_is_kept(
    failing: TestClient, root: Path
) -> None:
    create(failing, trend())
    tag = f'"{failing.get(f"/api/drawings/{SPACE}").json()["fingerprint"]}"'
    break_journal(root)
    r = failing.delete(f"/api/drawings/{SPACE}", headers={**GOOD, "If-Match": tag})
    assert r.status_code == 500
    assert failing.get(f"/api/drawings/{SPACE}").json()["count"] == 1


def test_a_journaled_change_that_fails_is_marked_aborted(
    failing: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fp = create(failing, trend())
    on_disk = (root / "drawings" / f"{SPACE}.json").read_bytes()

    def full(path: Path, data: bytes) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shelves, "replace_atomically", full)
    moved = {"id": "d1", "base": fp, "drawing": trend(price=90)}
    other = {"id": "d2", "base": None, "drawing": trend("d2")}
    assert change(failing, {"changes": [moved, other]}).status_code == 500
    assert (root / "drawings" / f"{SPACE}.json").read_bytes() == on_disk
    entries = failing.get(f"/api/drawings/{SPACE}/journal").json()["entries"]
    assert [e["op"] for e in entries] == ["create", "update", "create", "aborted"]
    assert entries[-1]["entries"] == 2 and "No space left" in entries[-1]["detail"]


def test_a_journaled_deletion_that_fails_is_marked_aborted(
    failing: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create(failing, trend())
    tag = f'"{failing.get(f"/api/drawings/{SPACE}").json()["fingerprint"]}"'
    unlink = Path.unlink

    def refused(path: Path, missing_ok: bool = False) -> None:
        if path.name == f"{SPACE}.json":
            raise PermissionError(13, "Permission denied")
        unlink(path, missing_ok)

    monkeypatch.setattr(Path, "unlink", refused)
    r = failing.delete(f"/api/drawings/{SPACE}", headers={**GOOD, "If-Match": tag})
    assert r.status_code == 500
    assert failing.get(f"/api/drawings/{SPACE}").json()["count"] == 1
    entries = failing.get(f"/api/drawings/{SPACE}/journal").json()["entries"]
    assert [e["op"] for e in entries] == ["create", "delete-space", "aborted"]
    assert entries[-1]["entries"] == 1


def test_a_change_too_big_to_save_is_not_journaled(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    create(client, trend())
    monkeypatch.setattr(drawings, "MAX_FILE_BYTES", 600)
    r = change(client, {"changes": [{"id": "d2", "base": None, "drawing": trend("d2")}]})
    assert r.status_code == 413
    entries = client.get(f"/api/drawings/{SPACE}/journal").json()["entries"]
    assert [e["op"] for e in entries] == ["create"]


def test_deleting_one_that_never_was_saved_is_not_journaled(client: TestClient) -> None:
    """Dibujar y borrar antes de que salga la petición manda un borrado sin `base` (r29, M4)."""
    r = change(client, {"changes": [{"id": "nobody", "base": None, "drawing": None}]})
    assert r.status_code == 200 and r.json()["drawings"] == {"nobody": None}
    assert client.get(f"/api/drawings/{SPACE}/journal").json()["entries"] == []


def test_what_a_conflict_says_goes_back_without_what_the_api_adds(client: TestClient) -> None:
    """Lo que da un 412 se reenvía sin lo que añade la API; con `supported`, 400 (r29, I2).

    El `current` de un conflicto lleva `fingerprint` y `supported`: sin ellos, y sin lo que pone el
    servidor, vale tal cual. La interfaz los quita (store.ts, `fromView` y `forServer`).
    """
    fp = create(client, trend())
    change(client, {"changes": [{"id": "d1", "base": fp, "drawing": trend(price=120)}]})
    r = change(client, {"changes": [{"id": "d1", "base": fp, "drawing": trend(price=90)}]})
    assert r.status_code == 412
    current = r.json()["conflicts"][0]["current"]
    assert {"fingerprint", "supported"} <= set(current)
    base = current["fingerprint"]
    server_set = {"fingerprint", "supported", "author", "created_at", "updated_at"}
    sent = {k: v for k, v in current.items() if k not in server_set}
    recolored = {**sent, "style": {"color": "#123456"}}
    bad = change(
        client,
        {"changes": [{"id": "d1", "base": base, "drawing": {**recolored, "supported": True}}]},
    )
    assert bad.status_code == 400 and "supported" in bad.json()["detail"]
    ok = change(client, {"changes": [{"id": "d1", "base": base, "drawing": recolored}]})
    assert ok.status_code == 200
    assert client.get(URL).json()["drawings"][0]["style"] == {"color": "#123456"}


def tools_of_the_interface(model_ts: str) -> set[str]:
    """Las herramientas de `TOOLS` en `web/src/drawing/model.ts`, leído como texto (sin node)."""
    start = model_ts.index("export const TOOLS: readonly Tool[] = [")
    end = model_ts.index("\n]\n", start)
    return set(re.findall(r"kind: '([a-z0-9-]+)'", model_ts[start:end]))


def test_the_server_knows_the_same_tools_as_the_interface() -> None:
    """Una herramienta nueva en la barra y no aquí saldría en la API con `supported: false` (M5)."""
    model_ts = (REPO / "web" / "src" / "drawing" / "model.ts").read_text()
    assert tools_of_the_interface(model_ts) == drawings.TOOLS
    assert len(drawings.TOOLS) == 17
