"""La copia del estado del vivo que trae `deploy-alarms.sh pull-state`, comprobada antes de usarla.

Lo que manda el servidor puede venir de un atacante, así que su tar no se extrae: se lee entero, se
comprueban sus cabeceras (`recorded.check_headers`) y cada miembro y, solo si todo vale, los
archivos los escribe este módulo en rutas que ya ha comprobado. Solo entran los que lee `parity`,
por su nombre exacto (`KINDS`), normales, una vez cada uno y con topes. Lo que llevan dentro lo
comprueba quien los lee: `parity` y `live` no cargan nada que pueda ejecutar código (velas y sobres
en JSON; cursores, `since/` y `engines/`, enteros en texto).

python -P -m cayiforge.alarms.pulled <copia.tar> <carpeta>

Sale con 0 si la escribió, con 5 si el tar llegó incompleto (se repite) y con 6 si trae algo que un
servidor honrado no manda: el tar se queda como prueba y no se escribe nada. Como `live` y
`parity`, queda fuera de `config.ENGINE`.
"""

import argparse
import os
import re
import shutil
import sys
import tarfile
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

from cayiforge.alarms import layout, live
from cayiforge.data import recorded
from cayiforge.data.bars import INTERVALS

# El tope del tar lo pone también deploy-alarms.sh al recibirlo (un test los compara). 90 días de
# `seen/` con todas las barras son unos 170 000 archivos y ~450 MB, si ninguna alarma pide mucho
# calentamiento (cada respuesta lo trae entero): por eso pasarse no se toma por manipulación.
MAX_TAR_BYTES = 1_000_000_000
MAX_MEMBERS = 500_000
MAX_ENVELOPE_BYTES = 1 << 20  # el del repartidor (MAX_ENVELOPE de spool.rs)
MAX_LIST_BYTES = 1_000_000  # `active` y un `since/`: unos 14 000 renglones


class Kind(NamedTuple):
    """Una clase de archivo de la copia: la forma entera de su ruta y su tamaño máximo."""

    name: str
    pattern: re.Pattern[str]
    max_bytes: int


def _kinds() -> tuple[Kind, ...]:
    """Construye las clases que se admiten, con las rutas de `layout`."""
    root = Path()
    sha = r"/[0-9a-f]{64}"
    pairs = "/(?:{})/(?:{})".format(
        "|".join(map(re.escape, live.PRECISIONS)), "|".join(map(re.escape, INTERVALS))
    )
    # La carpeta del día y el principio del nombre son el mismo día.
    seen = pairs + r"/(?P<day>[0-9]{8})/(?P=day)T[0-9]{6}Z\.json\.gz"
    shapes = [
        ("seen", layout.seen(root), seen, recorded.MAX_FILE_BYTES),
        ("envelopes", layout.outbox(root), r"/[A-Za-z0-9_-]{1,39}\.json", MAX_ENVELOPE_BYTES),
        ("cursor", layout.cursor(root), sha, 64),
        ("since", layout.since(root), sha, MAX_LIST_BYTES),
        ("engines", layout.engines(root), sha, 64),
        ("active", layout.active(root), "", MAX_LIST_BYTES),
    ]
    return tuple(
        Kind(name, re.compile(re.escape(folder.as_posix()) + tail), size)
        for name, folder, tail, size in shapes
    )


def _folders() -> frozenset[str]:
    """Construye las carpetas de camino a un archivo admitido, menos las de cada día."""
    root = Path()
    ends = [layout.outbox(root), layout.cursor(root), layout.since(root), layout.engines(root)]
    ends += [layout.seen(root) / i / b for i in live.PRECISIONS for b in INTERVALS]
    return frozenset(p.as_posix() for end in ends for p in (end, *end.parents)) - {"."}


KINDS = _kinds()
FOLDERS = _folders()
DAY_FOLDER = re.compile(r"(?P<pair>.+)/[0-9]{8}")


class File(NamedTuple):
    """Un archivo comprobado de la copia: su clase, su ruta en ella y su contenido."""

    kind: str
    name: str
    data: bytes


def check_end(tar_path: Path) -> None:
    """Comprueba el tamaño del tar y que trae el final que escribe siempre tar.

    :raises recorded.Incomplete: si no llegó nada o llegó cortado.
    :raises recorded.RecordedError: si pasa del tope.
    """
    size = tar_path.stat().st_size
    if size > MAX_TAR_BYTES:
        raise recorded.RecordedError(
            f"the copy is more than {MAX_TAR_BYTES} bytes (MAX_TAR_BYTES in pulled.py): an alarm "
            "with a very long warm-up makes it grow, and so would a compromised server"
        )
    if size == 0:
        raise recorded.Incomplete("nothing arrived (an empty tar)")
    with tar_path.open("rb") as f:
        f.seek(max(0, size - 1024))
        if size % 512 or f.read() != bytes(1024):
            raise recorded.Incomplete(f"the tar is cut short ({size} bytes)")


def files(tar_path: Path) -> Iterator[File]:
    """Recorre los archivos del tar, comprobando cada miembro antes de leerlo.

    Las carpetas se saltan si llevan a algún archivo admitido; las crea quien escribe.

    :raises recorded.Suspicious: si un miembro no es una carpeta de esas ni un archivo normal de
        `KINDS`, está repetido o pasa de un tope, o si el tar no se puede leer.
    """
    seen: set[str] = set()
    total = 0
    try:
        with tarfile.open(tar_path, "r:") as tar:
            for count, member in enumerate(tar, 1):
                total += member.size
                if count > MAX_MEMBERS or total > MAX_TAR_BYTES:
                    raise recorded.Suspicious(
                        f"more than {MAX_MEMBERS} members or {MAX_TAR_BYTES} bytes in the tar"
                    )
                name = member.name
                if name in seen:
                    raise recorded.Suspicious(f"{name!r} is twice in the tar")
                seen.add(name)
                if member.isdir() and is_folder(name):
                    continue
                kind = next((k for k in KINDS if k.pattern.fullmatch(name)), None)
                # Ni enlaces, ni dispositivos, ni dispersos (isfile() daría estos por buenos).
                if kind is None or member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE):
                    raise recorded.Suspicious(
                        f"unexpected member {name!r:.200} (type {member.type!r})"
                    )
                if member.size > kind.max_bytes:
                    raise recorded.Suspicious(f"{name} is {member.size} bytes")
                extracted = tar.extractfile(member)
                if extracted is None:  # no pasa con un archivo normal
                    raise recorded.Suspicious(f"cannot read {name}")
                yield File(kind.name, name, extracted.read())
    except (
        tarfile.TarError,
        EOFError,
        ValueError,
        RecursionError,
        MemoryError,
    ) as exc:  # check_end ya vio el final: no es corte
        raise recorded.Suspicious(f"not a valid tar ({exc})") from exc


def is_folder(name: str) -> bool:
    """Dice si `name` es una carpeta de camino a un archivo admitido."""
    day = DAY_FOLDER.fullmatch(name)
    if day is not None:
        return day["pair"].startswith("seen/") and day["pair"] in FOLDERS
    return name in FOLDERS


def unpack(tar_path: Path, folder: Path) -> Counter[str]:
    """Comprueba el tar entero y, si vale, escribe sus archivos en `folder`.

    Dos pasadas: nada se escribe hasta haber comprobado el último miembro. Se escribe en una carpeta
    aparte que al final pasa a ser `folder`: o están todos o no está ninguno.

    :returns: cuántos archivos hay de cada clase.
    :raises recorded.RecordedError: también `Suspicious` e `Incomplete`; no se escribe nada.
    :raises ValueError: si `folder` no está vacía.
    """
    if folder.is_symlink() or (folder.exists() and (not folder.is_dir() or any(folder.iterdir()))):
        raise ValueError(f"{folder} is not an empty folder")
    check_end(tar_path)
    recorded.check_headers(tar_path, MAX_MEMBERS)
    found = Counter(f.kind for f in files(tar_path))
    if missing := [k for k in ("cursor", "since") if not found[k]]:
        raise recorded.Incomplete(
            f"the copy has no live/{missing[0]}/ (has the live run with an alarm yet?)"
        )
    part = folder.with_name(f".{folder.name}.part")
    shutil.rmtree(part, ignore_errors=True)
    part.mkdir(parents=True)
    try:
        for f in files(tar_path):
            target = part / f.name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as out:
                out.write(f.data)
        os.replace(part, folder)  # sobre una carpeta vacía vale
    finally:
        shutil.rmtree(part, ignore_errors=True)
    return found


def main(argv: list[str] | None = None) -> int:
    """Interpreta la línea de órdenes y escribe la copia; devuelve el código de salida."""
    parser = argparse.ArgumentParser(prog="python -m cayiforge.alarms.pulled")
    parser.add_argument("tar", type=Path)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args(argv)
    try:
        found = unpack(args.tar, args.folder)
    except recorded.Incomplete as exc:
        print(f"pull-state: incomplete, nothing written: {exc}. Pull again", file=sys.stderr)
        return 5
    except recorded.Suspicious as exc:
        print(
            f"pull-state: POSSIBLE TAMPERING ON THE SERVER, nothing written: {exc}\n"
            f"The tar stays as evidence in {args.tar}. Do not extract it; tell the coordinator "
            '(docs/servidor.md, "Modelo de amenaza")',
            file=sys.stderr,
        )
        return 6
    except (recorded.RecordedError, OSError, ValueError) as exc:
        print(f"pull-state: error: {exc}", file=sys.stderr)
        return 1
    said = ", ".join(f"{found[k.name]} {k.name}" for k in KINDS)
    print(f"pull-state: {found.total()} files checked and written: {said}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
