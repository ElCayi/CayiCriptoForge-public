"""Tars que un servidor comprometido haría para ahogar a `tarfile`, para los tests de quien los lee.

Todos tienen que caer en `recorded.check_headers`, antes de que `tarfile` los abra.
"""

import tarfile
from pathlib import Path


def block(name: str, size: int = 0, kind: bytes = tarfile.REGTYPE) -> bytes:
    """Una cabecera suelta, con el tamaño que se le diga."""
    info = tarfile.TarInfo(name)
    info.size, info.type = size, kind
    return info.tobuf(tarfile.GNU_FORMAT)


def extended(kind: bytes, records: dict[str, str]) -> bytes:
    """Una cabecera extendida de PAX (`x`, `g`) con esas claves."""
    body = b""
    for key, value in records.items():
        text = f" {key}={value}\n".encode()
        length = len(text) + 1
        while len(str(length)) + len(text) != length:
            length += 1
        body += str(length).encode() + text
    return block("pax", len(body), kind) + body + bytes(-len(body) % 512)


END = bytes(1024)
MANY = {f"{i:07x}": "" for i in range(20_000)}
SPARSE = {"GNU.sparse.major": "1", "GNU.sparse.minor": "0", "GNU.sparse.realsize": "1000000",
          "GNU.sparse.name": "outbox/alarms/sp.json"}  # fmt: skip
# Lo que se pone detrás de los miembros de un tar honrado (`spoil`), por su nombre.
HOSTILE = {
    # Los cinco de la revisión: antes, 1,5 GB de memoria, +525 MB, una traza, y dos aceptados.
    "global": extended(b"g", MANY) + b"".join(block(f"live/engines/{i:064x}") for i in range(3000)),
    "pax": extended(b"x", MANY),
    "chain": extended(b"g", {"a": "b"}) * 600,
    "sparse": extended(b"x", SPARSE) + block("z", 512) + b"1\n0\n0\n".ljust(512, b"\0"),
    "after-the-end": END + block("live/active", 3) + b"zz\n".ljust(512, b"\0"),
    # Y los tamaños que harían leer otra cosa a cada uno.
    "folder": block("live/tmp", 512, tarfile.DIRTYPE) + block(f"live/engines/{'cd' * 32}"),
    "negative": block(f"live/engines/{'cd' * 32}", -512),
    "huge": block(f"live/engines/{'cd' * 32}", 1 << 40),
    "long": block("././@LongLink", 5, tarfile.GNUTYPE_LONGNAME) + b"name\0".ljust(512, b"\0"),
}


def spoil(tar: Path, bad: bytes) -> None:
    """Pone `bad` (uno de `HOSTILE`) detrás de los miembros de `tar`, y lo cierra."""
    whole = tar.read_bytes()
    members = whole[: len(whole.rstrip(b"\0")) + 511 & ~511]
    tar.write_bytes(members + bad + END)
