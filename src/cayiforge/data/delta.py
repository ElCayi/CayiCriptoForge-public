"""Lo que trae un `--pull` de north: solo lo nuevo, más un manifiesto de todo lo que tiene.

SOUTH manda en cada pull todas sus velas. north graba muchas más, así que manda solo los archivos
que le faltan al PC (scripts/hl-send.sh) y, delante, `manifest.txt`: el sha256, el tamaño y el
nombre de **todo** lo que ha sellado. Con él no se pierde ninguna comprobación:

- un archivo ya traído con otro sha256 en el manifiesto es un incidente, como si hubiera cambiado
  en el tar; uno que ya no está, una nota;
- cada archivo nuevo tiene que dar el sha256 de su línea, y no puede haber ninguno sin línea;
- el cuadre (`crosscheck`) mira lo de siempre: todo lo que el servidor dice tener, lo nuevo del tar
  y lo demás de las copias del PC. Cada copia se comprueba antes con el sha256 que apuntó el
  registro al traerla: si no coincide, el problema es del PC (`PcCopyError`), no del servidor.

Un servidor comprometido puede mentir en el manifiesto, y decir que un archivo sigue igual cuando
allí ha cambiado; pero también podía volver a mandar el contenido viejo. Lo que el PC usa es
siempre lo que ya trajo y comprobó (docs/servidor.md, "Modelo de amenaza").
"""

import gzip
import json
import re
import tarfile
from collections.abc import Collection
from pathlib import Path

import pandas as pd

from cayiforge.data import ledger, recorded
from cayiforge.data.bars import INTERVALS
from cayiforge.data.extras import EXTRA_NAME, check_extra
from cayiforge.data.quarantine import REVOKED
from cayiforge.data.recorded import FILE_NAME, MARK_NAME, Pull, RecordedError, Suspicious
from cayiforge.data.servers import Server

MANIFEST = "manifest.txt"
LINE = re.compile(r"([0-9a-f]{64}) ([0-9]{1,10}) (\S+)")
# ` marks-unread`: ops no pudo listar marks/, así que no dice nada de sus horas.
END = re.compile(r"end ([0-9]{1,10})(?P<unread> marks-unread)?")
# Unos 110 bytes por archivo: 27 MB al año. Al llegar, subirlo es fácil, pero antes hay que mirar
# cuánto tarda el pull (docs/datos.md, "Lo de north").
MAX_MANIFEST_BYTES = 150_000_000

Manifest = dict[str, tuple[int, str]]  # por nombre, el tamaño y el sha256


class PcCopyError(RecordedError):
    """Una copia del PC no es la que dice el registro: no se puede cuadrar nada con ella.

    No dice nada del servidor: ni bloquea ni es un incidente.
    """


def read(
    tar_path: Path,
    now: pd.Timestamp,
    archive: Path,
    server: Server,
    ignored: Collection[tuple[str, str]] = (),
) -> Pull:
    """Lee y comprueba un tar de `server` (docstring del módulo), sin extraer nada a disco.

    :param archive: el archivo del PC de ese servidor, con lo ya traído y su registro.
    :param ignored: los archivos ignorados al desbloquear (`ledger.ignored`).
    :returns: lo que hay que cuadrar, como `recorded.read_tar`. `members` es todo lo que el
        servidor dice tener (`listed`), venga en el tar (`sent`) o esté ya en el PC; sin las horas
        del mark que quedan para otro pull ni los extras que no tienen la forma esperada (`odd`).
    :raises Incomplete: si el tar llegó cortado.
    :raises Suspicious: si algo no es lo que manda un grabador honrado.
    :raises PcCopyError: si una copia del PC ha cambiado desde que se trajo.
    """
    recorded.check_whole(tar_path)
    recorded.check_headers(tar_path)  # el tope de archivos lo pone el del manifiesto
    pull = Pull(members={}, newest={})
    sent: set[str] = set()
    try:
        with tarfile.open(tar_path, "r:") as tar:
            manifest, pull.marks_unread = read_manifest(tar, server)
            while (member := tar.next()) is not None:
                take(pull, tar, member, manifest, sent, now, server, ignored)
                # Si no, guarda la cabecera de cada uno (~1 kB). Desde Python 3.13, `stream=True`.
                tar.members.clear()  # pyright: ignore[reportAttributeAccessIssue] (sin documentar)
    except (tarfile.TarError, EOFError) as e:
        raise Suspicious(f"not a valid tar ({e})") from e
    known = ledger.known(archive)
    seen = ledger.odd(archive) | known
    for name, about in manifest.items():
        if seen.get(name, about) != about:
            raise Suspicious(
                f"{name} is {about} in the server's manifest and {seen[name]} when it was "
                "brought; files never change"
            )
    # Lo más nuevo primero: así de cada vela solo se guarda su última versión.
    rest = sorted(manifest.keys() - sent, key=lambda name: name.split("/")[-1], reverse=True)
    for name in rest:
        take_copy(pull, name, manifest[name], known, archive, server, ignored)
    pull.sent, pull.listed = sent - pull.odd.keys(), set(manifest)
    pull.has_marks = any(map(recorded.is_mark, manifest))
    return pull


def read_manifest(tar: tarfile.TarFile, server: Server) -> tuple[Manifest, bool]:
    """Lee el manifiesto, que es el primer miembro del tar, y comprueba cada línea.

    :returns: el manifiesto, y si ops no pudo listar `marks/`.
    :raises Suspicious: si no está, no acaba en su `end`, repite un nombre, nombra algo que
        `server` no graba, o trae horas del mark diciendo que no pudo listarlas.
    """
    first = tar.next()
    if first is None or first.name != MANIFEST or not first.isfile():
        raise Suspicious(f"the tar does not start with its {MANIFEST}")
    if first.size > MAX_MANIFEST_BYTES:
        raise Suspicious(f"the manifest is {first.size} bytes, more than {MAX_MANIFEST_BYTES}")
    extracted = tar.extractfile(first)
    try:
        lines = (extracted.read() if extracted else b"").decode("ascii").split("\n")
    except UnicodeDecodeError as e:
        raise Suspicious(f"the manifest is not plain text ({e})") from e
    end = END.fullmatch(lines[-2]) if len(lines) > 1 and lines[-1] == "" else None
    if end is None or int(end[1]) != len(lines) - 2:
        raise Suspicious(
            f"the manifest is cut, or does not have the files it says ({lines[-2:]!r:.200})"
        )
    manifest: Manifest = {}
    for line in lines[:-2]:
        match = LINE.fullmatch(line)
        if match is None or not recorded_by(server, match[3]):
            raise Suspicious(f"not a line of a manifest: {line!r:.200}")
        if match[3] in manifest:
            raise Suspicious(f"{match[3]} is twice in the manifest")
        manifest[match[3]] = (int(match[2]), match[1])
    unread = end["unread"] is not None
    if unread and any(map(recorded.is_mark, manifest)):
        raise Suspicious("the manifest has mark hours, and says that marks/ could not be listed")
    return manifest, unread


def recorded_by(server: Server, name: str) -> bool:
    """Dice si `name` es el de un archivo que graba `server`: un mark, un extra o unas velas."""
    if candles := FILE_NAME.fullmatch(name):
        return candles["interval"] in server.intervals
    return bool(EXTRA_NAME.fullmatch(name) or MARK_NAME.fullmatch(name))


def take(
    pull: Pull,
    tar: tarfile.TarFile,
    member: tarfile.TarInfo,
    manifest: Manifest,
    sent: set[str],
    now: pd.Timestamp,
    server: Server,
    ignored: Collection[tuple[str, str]],
) -> None:
    """Lee un archivo del tar, comprueba que es el de su línea y su forma, y lo apunta en `pull`.

    :param sent: los ya leídos; le añade este.
    """
    name = member.name
    if name not in manifest:
        raise Suspicious(f"{name!r} is in the tar but not in its manifest")
    if name in sent:
        raise Suspicious(f"{name} is twice in the tar")
    if recorded.is_mark(name):
        data = recorded.read_mark(tar, member, name)
    elif FILE_NAME.fullmatch(name):
        data = recorded.read_member(tar, member, name, now, server.intervals, server.since)[2]
    elif member.isfile():
        data = recorded.read_response(tar, member, name, now, server.since)[1]
    else:
        raise Suspicious(f"unexpected member {name!r} (link, device or other non-file)")
    about = (len(data), recorded.sha256(data))
    if about != manifest[name]:
        raise Suspicious(f"{name} is {about}, but {manifest[name]} in the manifest")
    sent.add(name)
    pull.members[name] = about
    if not recorded.is_mark(name):  # `read_mark` ya lo ha mirado entero
        check(pull, name, data, server, ignored)


def take_copy(
    pull: Pull,
    name: str,
    about: tuple[int, str],
    known: Manifest,
    archive: Path,
    server: Server,
    ignored: Collection[tuple[str, str]],
) -> None:
    """Apunta en `pull` un archivo que el servidor tiene y no ha mandado, con la copia del PC.

    :param about: su tamaño y su sha256 en el manifiesto.
    :param known: los que apuntó el registro al traer cada archivo (`ledger.known`).
    """
    paths = (archive / name, archive / REVOKED / name)
    try:
        copy = next((p for p in paths if p.is_file()), None)
        # La del mark, ya anotada, la mira `ingest.missing_marks`.
        reads = copy is not None and not (recorded.is_mark(name) and name in known)
        data = copy.read_bytes() if copy and reads else b""
    except OSError as e:  # un disco que falla, o unos permisos cambiados
        raise PcCopyError(f"cannot read this PC's copy of {name} ({e})") from e
    if copy is None:
        if not recorded.is_mark(name):
            raise Suspicious(f"the server has {name} and this PC does not, but it did not send it")
        # No cupo en el tope del mark: queda para otro pull (`ingest`), también si ya se trajo
        # y falta en el PC (`ingest.missing_marks`).
        if name in known:
            pull.members[name] = about
        return
    if not reads:
        pull.members[name] = about
        return
    if (len(data), recorded.sha256(data)) != about:
        if name in known:
            raise PcCopyError(
                f"{copy} is not the file that was brought ({known[name][0]} bytes, sha256 "
                f"{known[name][1]})"
            )
        # Un corte entre copiarla y anotarla: nada dice cuál de las dos es la buena.
        raise Suspicious(
            f"{name} differs from the copy brought before; files never change. That copy, {copy}, "
            "was never recorded (a pull cut half way), so it can be the damaged one: if the server "
            "is clean, move it away, unblock and pull again, or this will repeat"
        )
    pull.members[name] = about
    if name not in known:  # copiada por un pull que se cortó antes de anotarla
        check(pull, name, data, server, ignored)
    elif FILE_NAME.fullmatch(name) and not recorded.skip_ignored(pull, name, ignored):
        # Con el sha256 de cuando se trajo, sus velas ya pasaron `recorded.check_file`.
        recorded.add_candles(pull, name, json.loads(gzip.decompress(data)))


def check(
    pull: Pull, name: str, data: bytes, server: Server, ignored: Collection[tuple[str, str]]
) -> None:
    """Comprueba la forma de un archivo y junta en `pull` sus velas, si las tiene.

    Un extra que no tiene la suya sale de `members` y va a `odd`.
    """
    if match := FILE_NAME.fullmatch(name):
        if not recorded.skip_ignored(pull, name, ignored):
            end, interval = recorded.end_time(name), INTERVALS[match["interval"]]
            rows = recorded.check_file(data, name, interval, end, server.since)
            recorded.add_candles(pull, name, rows)
    elif match := EXTRA_NAME.fullmatch(name):
        if why := check_extra(match["kind"], data, name, recorded.end_time(name)):
            pull.odd[name] = why
            pull.odd_about[name] = pull.members.pop(name)
    else:
        recorded.check_mark_gzip(name, data)
