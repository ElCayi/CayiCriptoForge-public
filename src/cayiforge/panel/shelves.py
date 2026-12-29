"""Estantes: las carpetas de JSON con nombre en las que el panel guarda lo suyo (docs/panel.md).

Es lo único que escribe el panel, y solo lo que es suyo (los espacios de trabajo y, más adelante,
los dibujos): nunca lo que juzga, como el registro de pruebas, los runs, las congeladas o el
catálogo (docs/backtest.md, garantía 5). Todo pasa por aquí para que las defensas estén en un solo
sitio:

- **Un registro cerrado** (`SHELVES`): el `kind` de la URL solo elige una entrada, nunca forma
  parte de una ruta, y la carpeta de cada estante es un único componente plano.
- **Contra CSRF** (`same_origin`, la dependencia de todo lo que escribe): JSON, la cabecera
  `X-Cayiforge: 1`, `Sec-Fetch-Site: same-origin` y un `Origin` igual al del propio panel.
- **Nombres** con lista blanca, la ruta resuelta dentro de su carpeta y nada de symlinks.
- **Topes** de tamaño y de número de elementos.
- **Escritura atómica:** un temporal en la misma carpeta, fsync y `os.replace`; para solo crear
  (`If-None-Match: *`), `os.link`, que falla si ya existe, también entre procesos.
- **"Cambiado en otro sitio"** (Pis1): cada elemento se lee con su huella (`ETag`, un hash del
  contenido, no la fecha) y una escritura o un borrado con `If-Match` solo se hace si sigue siendo
  esa; si no, 412 con el motivo `changed-elsewhere` en `X-Cayiforge-Reason`, distinto del 412 de
  "ese nombre ya existe" (`exists`). Comprobar y escribir van bajo un cerrojo de archivo de la
  carpeta (`.lock`, que nunca se borra), entre procesos (otros paneles) y entre hilos.

El servidor solo comprueba la forma por encima: lo valida del todo la interfaz al cargarlo.
"""

import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

# Un nombre: letras y cifras ASCII, espacios, `_`, `.` y `-`, que empieza por letra o cifra.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}")
NAME_RULE = (
    "1 to 64 characters: ASCII letters, digits, spaces, '_', '.' and '-', starting with a letter "
    "or digit, without '..' and not ending in '.' or a space"
)
# La carpeta de un estante: un componente plano, sin `/` ni puntos, que nunca puede ser `.`, `..`
# ni una carpeta oculta.
DIR = re.compile(r"[a-z][a-z0-9_-]*")
# El `id` de un espacio de trabajo (un UUID en minúsculas): no cambia al renombrarlo, y nombra el
# archivo de sus dibujos (drawings.py).
WORKSPACE_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# La cabecera con el motivo de un 412: `exists` (ya hay uno con ese nombre) o `changed-elsewhere`
# (otro lo cambió o lo borró desde que se leyó).
REASON = "X-Cayiforge-Reason"
# El cerrojo de cada carpeta de estante: un archivo fijo, que empieza por punto (la lista no lo ve).
LOCK = ".lock"


@dataclass(frozen=True)
class Shelf:
    """Un estante: su carpeta dentro de la raíz, sus topes y qué forma debe tener lo guardado.

    :param dir: la carpeta, un único componente plano (`DIR`).
    :param max_bytes: el tope de cada elemento, tal como llega y tal como se guarda.
    :param max_items: cuántos elementos puede haber; crear uno más da 409.
    :param validate: el error de forma de un elemento (ya un objeto con `version` entera), o None
        si vale.
    """

    dir: str
    max_bytes: int
    max_items: int
    validate: Callable[[dict[str, Any]], str | None]

    def __post_init__(self) -> None:
        if not DIR.fullmatch(self.dir):
            raise ValueError(f"shelf dir {self.dir!r} must be one flat path component")


def workspace_shape(item: dict[str, Any]) -> str | None:
    """Dice qué le falta a un espacio de trabajo (web/src/workspaces.ts), solo por encima."""
    if not isinstance(item.get("panel"), dict):
        return "a workspace needs a 'panel' object"
    if not isinstance(item.get("studies"), dict):
        return "a workspace needs a 'studies' object"
    if not isinstance(item.get("helpOnHover"), bool):
        return "a workspace needs 'helpOnHover' as true or false"
    if "id" in item and not (isinstance(item["id"], str) and WORKSPACE_ID.fullmatch(item["id"])):
        return "a workspace's 'id' is a lowercase UUID"
    if "drawings" in item:
        return "a saved workspace does not carry its drawings (they are in their own shelf)"
    return None


SHELVES = {
    "workspaces": Shelf(
        dir="workspaces", max_bytes=256 * 1024, max_items=200, validate=workspace_shape
    ),
}


def shelf_for(kind: str) -> Shelf:
    """Devuelve el estante `kind` del registro, o 404 si no está."""
    if kind not in SHELVES:
        raise HTTPException(404, f"unknown shelf {kind}")
    return SHELVES[kind]


def same_origin(request: Request) -> None:
    """Se niega con 403 a una escritura que no venga de la propia interfaz del panel.

    Cualquier página abierta en el navegador puede mandar peticiones a 127.0.0.1. JSON y una
    cabecera propia obligan al navegador a preguntar antes (preflight), y sin CORS la respuesta es
    no. `Sec-Fetch-Site: same-origin` y el `Origin` exacto dejan fuera además otro puerto de
    127.0.0.1, que sería `same-site` (docs/panel.md).
    """
    headers = request.headers
    if request.method in ("PUT", "POST"):
        media = headers.get("content-type", "").split(";")[0].strip().lower()
        if media != "application/json":
            raise HTTPException(403, "write refused: the body must be application/json")
    if headers.get("x-cayiforge") != "1":
        raise HTTPException(403, "write refused: the X-Cayiforge header is missing")
    if headers.get("sec-fetch-site") != "same-origin":
        raise HTTPException(403, "write refused: the request does not come from the panel's page")
    host = headers.get("host")
    if not host or headers.get("origin") != f"http://{host}":
        raise HTTPException(403, "write refused: its Origin is not the panel's")


def valid_name(name: str) -> bool:
    """Dice si `name` es un nombre válido de elemento (`NAME_RULE`)."""
    return bool(NAME.fullmatch(name)) and ".." not in name and not name.endswith((".", " "))


def check_name(name: str) -> None:
    """Da 400 si `name` no es un nombre válido de elemento (`NAME_RULE`)."""
    if not valid_name(name):
        raise HTTPException(400, f"bad name {name!r}: {NAME_RULE}")


def folder(root: Path, shelf: Shelf) -> Path:
    """Devuelve la carpeta del estante en `root`, exista o no.

    Una que exista y sea un symlink, o no sea una carpeta, da 403: podría llevar fuera.
    """
    path = root / shelf.dir
    if os.path.lexists(path) and (path.is_symlink() or not path.is_dir()):
        raise HTTPException(403, f"refused: {shelf.dir}/ is a symlink or not a folder")
    return path


def item_path(base: Path, name: str) -> Path:
    """Devuelve la ruta del elemento `name` en la carpeta `base`, ya comprobada.

    Dos defensas, no una: el nombre con lista blanca, y la ruta resuelta colgando de la carpeta y
    sin symlink.
    """
    check_name(name)
    path = base / f"{name}.json"
    if path.is_symlink() or (os.path.lexists(path) and not path.is_file()):
        raise HTTPException(403, f"refused: {name}.json is a symlink or not a file")
    if path.resolve().parent != base.resolve():
        raise HTTPException(400, f"bad name {name!r}: it leaves its folder")
    return path


def fingerprint(data: bytes) -> str:
    """La huella de lo guardado: sha256 de sus bytes, en hex (Pis1: el contenido, no la fecha)."""
    return hashlib.sha256(data).hexdigest()


def etag(data: bytes) -> str:
    """La huella como `ETag` (entre comillas, como manda HTTP)."""
    return f'"{fingerprint(data)}"'


def changed_elsewhere(name: str) -> HTTPException:
    """El 412 de "cambiado en otro sitio" (Pis1), distinto del de "ya existe"."""
    return HTTPException(
        412,
        f"{name} changed elsewhere since this page read it",
        headers={REASON: "changed-elsewhere"},
    )


def already_exists(name: str) -> HTTPException:
    """El 412 de "ese nombre ya existe" (`If-None-Match: *`)."""
    return HTTPException(412, f"{name} already exists", headers={REASON: "exists"})


@contextlib.contextmanager
def lock(base: Path) -> Iterator[None]:
    """Toma el cerrojo de la carpeta `base` mientras dura el bloque.

    `flock` sobre el `.lock` de la carpeta (no `lockf`, que no separa dos hilos del mismo
    proceso): cada uno abre el archivo y espera a los demás, otros paneles incluidos. El archivo
    nunca se borra: borrarlo dejaría a dos procesos con cerrojos sobre archivos distintos.
    """
    path = base / LOCK
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def entry(path: Path) -> dict[str, Any]:
    """Devuelve la fila de un elemento en la lista: nombre, cuándo se guardó (UTC) y bytes."""
    st = path.lstat()
    updated = datetime.fromtimestamp(st.st_mtime, UTC).isoformat(timespec="seconds")
    return {"name": path.stem, "updated_at": updated, "bytes": st.st_size}


def items(base: Path) -> list[Path]:
    """Devuelve los elementos de la carpeta, por nombre sin distinguir mayúsculas.

    Solo archivos normales con nombre válido, los mismos que se pueden pedir: ni los temporales
    (empiezan por punto) ni symlinks.
    """
    found = [
        p for p in base.glob("*.json") if valid_name(p.stem) and p.is_file() and not p.is_symlink()
    ]
    return sorted(found, key=lambda p: (p.stem.casefold(), p.stem))


def listing(root: Path, shelf: Shelf) -> list[dict[str, Any]]:
    """Devuelve la lista del estante; vacía si su carpeta aún no existe (no la crea).

    Uno que otro panel borra mientras se lista se salta.
    """
    base = folder(root, shelf)
    rows: list[dict[str, Any]] = []
    for path in items(base) if base.is_dir() else []:
        with contextlib.suppress(FileNotFoundError):
            rows.append(entry(path))
    return rows


def read(root: Path, shelf: Shelf, name: str) -> bytes:
    """Devuelve el JSON guardado de `name`, tal cual; 404 si no está y 413 si pasa del tope.

    También 404 si otro panel lo borra justo antes de abrirlo.
    """
    path = item_path(folder(root, shelf), name)
    if not path.is_file():
        raise HTTPException(404, f"{name} not found")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise HTTPException(404, f"{name} not found") from None
    with os.fdopen(fd, "rb") as f:
        data = f.read(shelf.max_bytes + 1)
    if len(data) > shelf.max_bytes:
        raise HTTPException(413, f"{name} is larger than {shelf.max_bytes} bytes")
    return data


async def body(request: Request, limit: int) -> bytes:
    """Lee el cuerpo de la petición, con 413 en cuanto pase de `limit` bytes.

    Primero por `Content-Length` y después leyendo con límite, porque esa cabecera puede faltar
    o mentir.
    """
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, f"larger than the limit of {limit} bytes")
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise HTTPException(413, f"larger than the limit of {limit} bytes")
    return bytes(data)


def loads(data: bytes) -> object:
    """Lee JSON estricto: sin NaN ni Infinity, ni números que no caben en un float; si no, 400."""

    # Python acepta NaN e Infinity al leer, pero no son JSON: el navegador no los entendería.
    def reject_constant(word: str) -> None:
        raise ValueError(f"{word} is not JSON")

    # Un número que se sale de un float (1e400) Python lo lee como infinito, sin pasar por
    # parse_constant, y luego no se podría guardar como JSON.
    def finite(text: str) -> float:
        number = float(text)
        if not math.isfinite(number):
            raise ValueError(f"{text} is too large a number")
        return number

    try:
        return json.loads(data, parse_constant=reject_constant, parse_float=finite)
    except (ValueError, RecursionError) as e:
        raise HTTPException(400, f"not valid JSON: {e}") from None


def parse(shelf: Shelf, data: bytes) -> dict[str, Any]:
    """Lee un elemento y comprueba su forma; si no vale, 400.

    Un objeto JSON con `version` entera, y la forma que pida el estante.
    """
    item = loads(data)
    if not isinstance(item, dict):
        raise HTTPException(400, "it must be a JSON object")
    version = item.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise HTTPException(400, "it needs a whole-number 'version'")
    problem = shelf.validate(item)
    if problem:
        raise HTTPException(400, problem)
    return item


def current(path: Path) -> bytes | None:
    """Lo que hay guardado en `path` ahora, o None si no está."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        return f.read()


def write(
    root: Path,
    shelf: Shelf,
    name: str,
    data: bytes,
    create_only: bool = False,
    if_match: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Guarda `data` como el elemento `name`, de forma atómica; da su fila y su `ETag`.

    Se guarda reescrito con sangría, para que se pueda leer a mano. Con `create_only`
    (`If-None-Match: *`), si ya existe da 412 `exists` y no lo pisa, también si otro proceso lo
    crea a la vez (otro panel sobre la misma carpeta). Con `if_match` (el `ETag` con que se leyó),
    solo si sigue siendo ese; si otro lo cambió o lo borró, 412 `changed-elsewhere` (Pis1). Uno
    nuevo más allá de `max_items`, 409.
    """
    check_name(name)  # un nombre malo no debe llegar a crear la carpeta
    item = parse(shelf, data)
    text = json.dumps(item, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    try:
        out = text.encode()
    except UnicodeEncodeError:  # un surrogate suelto (\ud800): JSON lo deja, UTF-8 no
        raise HTTPException(400, "not valid JSON: a lone surrogate is not text") from None
    if len(out) > shelf.max_bytes:
        raise HTTPException(413, f"larger than the limit of {shelf.max_bytes} bytes")
    base = folder(root, shelf)
    base.mkdir(exist_ok=True)
    path = item_path(base, name)
    with lock(base):
        before = current(path)
        if before is not None and create_only:
            raise already_exists(name)
        if if_match is not None and (before is None or etag(before) != if_match):
            raise changed_elsewhere(name)
        if before is None and len(items(base)) >= shelf.max_items:
            limit = shelf.max_items
            raise HTTPException(409, f"there are already {limit}, the limit: delete one first")
        try:
            replace_atomically(path, out, create_only)
        except FileExistsError:
            raise already_exists(name) from None
    return entry(path), etag(out)


def replace_atomically(path: Path, data: bytes, create_only: bool = False) -> None:
    """Escribe `data` en `path` de golpe: un corte deja lo de antes o lo nuevo, nunca a medias.

    Un temporal en la misma carpeta (empieza por punto, así que la lista no lo ve), fsync y
    `os.replace`; si algo falla, el temporal se borra. Con `create_only`, en vez de `os.replace`,
    `os.link`, que en una sola operación del sistema crea `path` o, si ya existe, falla con
    `FileExistsError` sin tocarlo. Al final, fsync de la carpeta, para que el cambio de nombre
    también sobreviva a un apagón.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if create_only:
            os.link(tmp, path)
            os.unlink(tmp)
        else:
            os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def remove(root: Path, shelf: Shelf, name: str, if_match: str | None = None) -> None:
    """Borra el elemento `name`; 404 si no está (también si otro panel acaba de borrarlo).

    Con `if_match`, solo si sigue siendo lo que se leyó; si no, 412 `changed-elsewhere` (Pis1).
    """
    base = folder(root, shelf)
    path = item_path(base, name)
    if not path.is_file():
        raise HTTPException(404, f"{name} not found")
    with lock(base):
        before = current(path)
        if before is None:
            raise HTTPException(404, f"{name} not found")
        if if_match is not None and etag(before) != if_match:
            raise changed_elsewhere(name)
        try:
            path.unlink()
        except FileNotFoundError:
            raise HTTPException(404, f"{name} not found") from None
