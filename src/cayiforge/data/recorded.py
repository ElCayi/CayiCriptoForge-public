"""Las velas de Hyperliquid que graba el servidor (server/hl-recorder), ya traídas al PC.

El servidor guarda cada respuesta de `candleSnapshot` tal cual, comprimida, en
`candles/<intervalo>/<fin>.json.gz`, donde `<fin>` es el `endTime` pedido (UTC,
`AAAAMMDDTHHMMSSZ`). El PC las trae en un tar (scripts/record-hyperliquid.sh --pull) y las copia
a su archivo, `data/raw/hyperliquid/`, que tampoco se sobrescribe nunca: es la única copia de lo
que ya salió de la ventana de la API. Detalles: docs/datos.md.

En el mismo tar llegan las horas selladas del mark (`marks/<primera>_<última>.jsonl.gz`,
docs/servidor.md), que se copian crudas, sin ingerirlas: el mark solo vive en el servidor.
"""

import gzip
import hashlib
import io
import json
import os
import re
import tarfile
import zlib
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

import pandas as pd

from cayiforge.data.bars import INTERVALS, Interval
from cayiforge.data.hyperliquid import clean_candles

# Los intervalos que graba el servidor: los de server/hl-recorder/hl_recorder.py (un test lo
# exige), solo los que la API pierde pronto. Si el catálogo gana uno, el
# servidor no lo graba solo, y el aviso no debe esperarlo.
RECORDED_INTERVALS = ("1m", "5m", "15m")
# ASCII: `\d` admitiría las cifras de otros alfabetos, y con ellas otro nombre para la misma hora.
FILE_NAME = re.compile(r"candles/(?P<interval>[0-9a-z]+)/(?P<end>\d{8}T\d{6}Z)\.json\.gz", re.ASCII)
# Las horas selladas del mark: las horas de llegada de su primera y su última línea, y `-2`, `-3`…
# si el grabador ya tenía ese nombre con otro contenido.
MARK_NAME = re.compile(
    r"marks/(?P<first>\d{8}T\d{6}\.\d{3}Z)_(?P<last>\d{8}T\d{6}\.\d{3}Z)"
    r"(-[2-9]|-[1-9][0-9]+)?\.jsonl\.gz",
    re.ASCII,
)
MARK_FORMAT = "%Y%m%dT%H%M%S.%fZ"
# Una hora del mark ocupa unos 650 kB sin comprimir, y el grabador deja de escribir precios
# pasados 32 MB (su MAX_SEGMENT_BYTES): el doble, para él comprimido y descomprimido.
MAX_MARK_BYTES = 64_000_000
# Los directorios que `tar -cf - candles` mete en el tar: `candles/` y uno por intervalo.
DIR_NAME = re.compile(r"(candles(/[0-9a-z]+)?)?/?")
END_FORMAT = "%Y%m%dT%H%M%SZ"
# La ventana entera de 1m comprimida ocupa unos 120 kB, y descomprimida unos 700 kB: un archivo
# mucho mayor no es del grabador, que tampoco guarda respuestas de más de 8 MB. Los topes evitan
# que un tar hecho a mala fe (una bomba de gzip, millones de miembros) agote la memoria del PC.
MAX_FILE_BYTES = 5_000_000
MAX_JSON_BYTES = 8_000_000  # el MAX_RESPONSE_BYTES del grabador
# Las velas, unos 6 600 archivos y 25 MB al año: estos topes dan para más de diez. El mark, unas
# 8 800 horas y ~430 MB al año: el pull trae solo las que faltan en el PC, y como mucho 500 MB
# por pull (max_mark_bytes en scripts/record-hyperliquid.sh), así que ni el primero tras años
# grabando pasa de aquí.
MAX_MEMBERS = 200_000
MAX_TAR_BYTES = 1_000_000_000
# Lo que abarca una respuesta de `candleSnapshot`: 5000 velas, más lo que la API tarda en
# recortar su ventana, que empieza en un punto fijo y crece (unas 4 h de velas de más el
# 2026-11-11, docs/datos.md; aquí, el doble). Ninguna vela grabada puede ser más vieja que eso
# antes de su `fin`: si no, un atacante podría escribir el camino de dentro de tramos viejos que
# solo se cuadran contra velas gruesas.
API_ROWS = 5000
API_LAG = pd.Timedelta("8h")
# Un tope de filas por archivo holgado, para rechazar antes de mirar vela a vela.
MAX_ROWS = 10_000
# Ninguna grabación es anterior al grabador: el día de su instalación, en UTC
# (docs/servidor.md).
RECORDING_SINCE = pd.Timestamp("2026-11-12", tz="UTC")
# El servidor graba cada 4 h: sin nada en 12 h han fallado al menos dos seguidas.
STALE_AFTER = pd.Timedelta("12h")
# El grabador no graba con su reloj a más de 60 s del de la API, y el PC no trae nada con el suyo
# igual de desviado (MAX_CLOCK_SKEW): un `fin` posterior a la hora del PC más este margen no
# puede ser de una grabación real, y sus velas se tomarían por cerradas antes de tiempo.
CLOCK_MARGIN = pd.Timedelta("3min")
MAX_CLOCK_SKEW = pd.Timedelta("60s")
# Precios y volumen, como los da la API (12 caracteres como mucho el 2026-11-11): un número
# enorme no es de una vela, y comprobarlo y guardarlo ocuparía memoria sin tope.
NUMBER = re.compile(r"[0-9]+(\.[0-9]+)?")  # \d aceptaría otros dígitos de Unicode
MAX_NUMBER_CHARS = 32
MAX_TRADES = 10**12


class RecordedError(Exception):
    """Lo traído del servidor no se puede importar; no se importa nada de ese tar."""


class Suspicious(RecordedError):
    """Algo que un servidor sano no manda nunca: posible manipulación (un incidente).

    Rutas que escapan, enlaces, dispositivos, bombas, velas que no son de BTC o de su intervalo,
    números u horas imposibles, un archivo ya traído que ha cambiado o velas que no cuadran con
    las oficiales.
    """


class Incomplete(RecordedError):
    """Un fallo inocente: el tar llegó cortado o no se pudo comprobar. Se reintenta otro día."""


class Candle(NamedTuple):
    """Lo que el cuadre mira de una vela grabada: lo demás (otras claves) se descarta."""

    open: str
    high: str
    low: str
    close: str
    volume: str
    trades: int


def candle_of(raw: dict) -> Candle:
    """Saca de una vela de `candleSnapshot` lo que mira el cuadre."""
    return Candle(raw["o"], raw["h"], raw["l"], raw["c"], raw["v"], raw.get("n", 0))


@dataclass
class Pull:
    """Lo leído y comprobado de un tar del servidor."""

    # El tamaño y el sha256 de cada archivo, por su ruta en el tar. El contenido no se guarda: un
    # tar de 1 GB no cabe en memoria, y `import_files` lo vuelve a leer de la evidencia.
    members: dict[str, tuple[int, str]]
    newest: dict[str, pd.Timestamp]  # el `fin` más reciente de cada intervalo
    # Por intervalo, la última versión grabada de cada vela (por su apertura, en ms), con el
    # `fin` (en ms) del archivo de donde sale.
    candles: dict[str, dict[int, tuple[Candle, int]]] = field(default_factory=dict)
    # Por intervalo, la apertura (ms) de la primera vela de cada archivo, por su `fin` (ms), o None
    # si se ignoró al desbloquear: dice al cuadre qué archivo sigue a otro y si trae la ventana
    # entera de la API (`crosscheck.lost_reason`).
    starts: dict[str, dict[int, int | None]] = field(default_factory=dict)
    # Los archivos del tar ignorados al desbloquear (`ledger.ignored`): ni se miran sus velas ni
    # se copian.
    ignored: set[str] = field(default_factory=set)
    # Si el servidor tiene `marks/` y pudo listarlo: entonces el tar trae su directorio.
    has_marks: bool = False
    # De un pull de solo lo nuevo (`delta`): los nombres que vienen en el tar y los de todo lo que
    # el servidor dice tener. En uno completo, None: los dos son `members`.
    sent: set[str] | None = None
    listed: set[str] | None = None
    marks_unread: bool = False  # de ese pull: ops no pudo listar `marks/` en el servidor
    # Los extras de north que no tienen la forma esperada, y por qué: no se importan. Su tamaño y su
    # sha256, en `odd_about`, sí se anotan: tampoco ellos pueden cambiar.
    odd: dict[str, str] = field(default_factory=dict)
    odd_about: dict[str, tuple[int, str]] = field(default_factory=dict)


def end_time(path: Path | str) -> pd.Timestamp:
    """Devuelve el `endTime` con que se pidió un archivo grabado, sacado de su nombre.

    :raises ValueError: si no es una hora posible.
    """
    # `pd.to_datetime` tarda 12 veces más, y un pull de north lo pide por cada archivo que tiene.
    end = datetime.strptime(str(path).rsplit("/", 1)[-1].split(".")[0], END_FORMAT)
    return pd.Timestamp(end.replace(tzinfo=UTC))


def is_mark(name: str) -> bool:
    """Dice si `name`, de un miembro del tar o del archivo del PC, es una hora del mark.

    Solo por dónde está: que tenga la forma de una hora sellada lo comprueba `read_mark`.
    """
    return name.startswith("marks/")


def import_tar(
    tar_path: Path, archive: Path, now: pd.Timestamp | None = None
) -> tuple[int, dict[str, pd.Timestamp]]:
    """Lee y comprueba `tar_path` (`read_tar`) y copia a `archive` los archivos que aún no tiene.

    Sin el cuadre con las velas oficiales, que hace la ingesta (`crosscheck`).

    :param now: la hora del PC (por defecto, la actual), para rechazar los `fin` futuros.
    :returns: cuántos archivos son nuevos, y el `fin` más reciente de cada intervalo en el tar.
    :raises RecordedError: `Suspicious` o `Incomplete`; entonces no se copia nada.
    """
    pull = read_tar(tar_path, now or pd.Timestamp.now(tz="UTC"))
    return len(import_files(tar_path, pull.members, archive)), pull.newest


def import_files(
    tar_path: Path,
    members: dict[str, tuple[int, str]],
    archive: Path,
    skip: Collection[str] = (),
) -> list[str]:
    """Copia a `archive` los archivos de `members` que aún no tiene; devuelve cuáles, ordenados.

    Los lee otra vez de `tar_path`, ya comprobado por `read_tar` (la evidencia, en el PC y en
    solo lectura), y cada uno tiene que dar el sha256 de entonces. Un archivo que ya está tiene
    que ser idéntico: el servidor nunca reescribe, así que una diferencia es una manipulación, y
    entonces no se copia nada. Los de `skip` (los revocados) ni se miran ni se copian.

    :raises Suspicious: si alguno ya está y difiere.
    """
    members = {name: about for name, about in members.items() if name not in skip}
    for name, (_, sha) in members.items():
        target = archive / name
        if target.exists() and sha256(target.read_bytes()) != sha:
            raise Suspicious(f"{name} differs from the copy brought before; files never change")
    new = {name for name in members if not (archive / name).exists()}
    with tarfile.open(tar_path, "r:") as tar:
        for member in tar:
            name = member.name.removeprefix("./")
            extracted = tar.extractfile(member) if name in new else None
            if extracted is None:
                continue
            data = extracted.read()
            if sha256(data) != members[name][1]:  # la evidencia es del PC: no debería pasar
                raise RecordedError(f"{name} changed in {tar_path} since it was checked")
            save(data, archive / name)
    return sorted(new)


def sha256(data: bytes) -> str:
    """Devuelve el sha256 de `data` en hexadecimal."""
    return hashlib.sha256(data).hexdigest()


def read_tar(tar_path: Path, now: pd.Timestamp, ignored: Collection[tuple[str, str]] = ()) -> Pull:
    """Lee en memoria los archivos grabados de `tar_path`, comprobando cada uno.

    Nunca extrae nada a disco: cada miembro se lee en memoria y, si todo cuadra, `import_files`
    lo escribe en una ruta construida con su nombre ya validado. Solo acepta archivos
    `candles/<intervalo>/<fin>.json.gz` normales, cada uno una vez, de intervalos que graba el
    servidor, con un `fin` entre `RECORDING_SINCE` y `now` (más `CLOCK_MARGIN`) y con velas que
    pasan `check_file`, y horas del mark que pasan `read_mark`. De los de `ignored` (nombre y
    sha256), sus velas ni se miran.

    :raises Incomplete: si el tar llegó cortado (le falta el final que escribe tar).
    :raises Suspicious: si algo no tiene la forma esperada, o si un archivo ignorado ha cambiado.
    """
    check_whole(tar_path)
    check_headers(tar_path, MAX_MEMBERS)
    pull = Pull(members={}, newest={})
    members = total = 0
    try:
        with tarfile.open(tar_path, "r:") as tar:
            for member in tar:
                members, total = members + 1, total + member.size
                if members > MAX_MEMBERS or total > MAX_TAR_BYTES:
                    raise Suspicious(
                        f"more than {MAX_MEMBERS} members or {MAX_TAR_BYTES} bytes in the tar"
                    )
                name = member.name.removeprefix("./")
                if member.isdir() and DIR_NAME.fullmatch(name):
                    continue
                if member.isdir() and name.rstrip("/") == "marks":
                    pull.has_marks = True
                    continue
                if name in pull.members:  # tar no mete dos veces el mismo archivo
                    raise Suspicious(f"{name} is twice in the tar")
                if is_mark(name):
                    data = read_mark(tar, member, name)
                    pull.members[name] = (len(data), sha256(data))
                    continue
                interval, end, data = read_member(tar, member, name, now)
                pull.members[name] = (len(data), sha256(data))
                if not skip_ignored(pull, name, ignored):
                    add_candles(pull, name, check_file(data, name, INTERVALS[interval], end))
    except (tarfile.TarError, EOFError) as e:  # con su final, un tar ilegible no es un corte
        raise Suspicious(f"not a valid tar ({e})") from e
    return pull


def check_whole(tar_path: Path) -> None:
    """Comprueba, sin abrirlo, que un tar traído del servidor llegó entero y no pasa del tope.

    :raises Incomplete: si llegó vacío o cortado.
    :raises Suspicious: si pasa de `MAX_TAR_BYTES`.
    """
    size = tar_path.stat().st_size
    if size > MAX_TAR_BYTES:
        raise Suspicious(f"the tar is {size} bytes, more than {MAX_TAR_BYTES}")
    if size == 0:
        raise Incomplete("nothing arrived (an empty tar)")
    # tar termina siempre con dos bloques de ceros (y GNU tar rellena hasta 10 kB): sin ellos, la
    # conexión se cortó a medias. Se mira antes de abrirlo, así que un tar cortado nunca se
    # confunde con uno manipulado.
    with open(tar_path, "rb") as f:
        f.seek(max(0, size - 1024))
        if size % 512 or f.read() != bytes(1024):
            raise Incomplete(f"the tar is cut short ({size} bytes, no end-of-archive marker)")


def check_headers(tar_path: Path, max_members: int | None = None) -> None:
    """Comprueba las cabeceras de un tar del servidor, de 512 en 512 bytes, antes de abrirlo.

    `tarfile` lee y guarda en memoria las cabeceras extendidas (`x`, `g`, `L`) antes de dar un
    miembro, así que un tar pequeño puede gastar gigas o agotar la recursión. El servidor honrado
    no usa ninguna: solo archivos normales, carpetas y, al final, ceros. Lo llaman todos los que
    leen un tar del servidor: `read_tar`, `delta.read` y `alarms.pulled`.

    :param max_members: los miembros que admite; sin él, los que quepan en el tar.
    :raises Suspicious: si hay otra cosa, si un tamaño no cabe en el tar o si pasa del tope de
        miembros.
    """
    size = tar_path.stat().st_size
    zeros = bytes(tarfile.BLOCKSIZE)
    with tar_path.open("rb") as f:
        count = position = 0
        while (block := f.read(tarfile.BLOCKSIZE)) != zeros:
            count += 1
            if max_members is not None and count > max_members:
                raise Suspicious(f"more than {max_members} members or no end in the tar")
            try:
                info = tarfile.TarInfo.frombuf(block, "utf-8", "surrogateescape")
            except (tarfile.TarError, ValueError) as e:
                raise Suspicious(f"not a valid tar ({e})") from e
            if info.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
                raise Suspicious(
                    f"unexpected member {info.name!r:.200} (link, device or other non-file, "
                    f"type {info.type!r})"
                )
            # Lo de una carpeta no se lo salta tarfile: con tamaño, cada uno leería otra cosa.
            blocks = -(-info.size // tarfile.BLOCKSIZE)
            position += tarfile.BLOCKSIZE * (1 + blocks)
            if info.size < 0 or position > size or (info.isdir() and info.size):
                raise Suspicious(f"{info.name!r:.200} says it is {info.size} bytes")
            f.seek(position)
        while rest := f.read(1 << 20):
            if rest.count(0) != len(rest):
                raise Suspicious("there is something after the end of the tar")


def skip_ignored(pull: Pull, name: str, ignored: Collection[tuple[str, str]]) -> bool:
    """Apunta en `pull` el `fin` del archivo de velas `name` y dice si está ignorado.

    De uno ignorado (`ledger.ignored`) no se miran las velas: solo queda que está y su `fin`.

    :param name: ya en `pull.members`, con su sha256.
    :raises Suspicious: si se ignoró otro contenido con ese nombre.
    """
    interval, end = name.split("/")[1], end_time(name)
    pull.newest[interval] = max(pull.newest.get(interval, end), end)
    if (name, pull.members[name][1]) in ignored:
        pull.ignored.add(name)
        pull.starts.setdefault(interval, {})[int(end.timestamp() * 1000)] = None
        return True
    if any(name == other for other, _ in ignored):
        raise Suspicious(
            f"{name} was ignored when unblocking, and now it has another content; "
            "files never change"
        )
    return False


def add_candles(pull: Pull, name: str, rows: list[dict]) -> None:
    """Junta en `pull` las velas del archivo `name`: de cada una, queda la del `fin` más nuevo."""
    interval, end_ms = name.split("/")[1], int(end_time(name).timestamp() * 1000)
    pull.starts.setdefault(interval, {})[end_ms] = rows[0]["t"]
    versions = pull.candles.setdefault(interval, {})
    for c in rows:
        if c["t"] not in versions or versions[c["t"]][1] < end_ms:
            versions[c["t"]] = (candle_of(c), end_ms)


def read_member(
    tar: tarfile.TarFile,
    member: tarfile.TarInfo,
    name: str,
    now: pd.Timestamp,
    intervals: Collection[str] = RECORDED_INTERVALS,
    since: pd.Timestamp | None = None,
) -> tuple[str, pd.Timestamp, bytes]:
    """Lee un archivo grabado del tar, comprobando su nombre, su tipo, su tamaño y su `fin`.

    Sus velas, no: eso es `check_file`.

    :param intervals: los que graba su servidor (`servers`); por defecto, los de SOUTH.
    :param since: desde cuándo graba; por defecto, `RECORDING_SINCE`.
    :returns: su intervalo, su `fin` y su contenido.
    :raises Suspicious: si no es un archivo grabado válido.
    """
    match = FILE_NAME.fullmatch(name)
    if not (member.isfile() and match and match["interval"] in intervals):
        kind = "file" if member.isfile() else "link, device or other non-file"
        raise Suspicious(f"unexpected member {member.name!r} ({kind})")
    end, data = read_response(tar, member, name, now, since)
    return match["interval"], end, data


def read_response(
    tar: tarfile.TarFile,
    member: tarfile.TarInfo,
    name: str,
    now: pd.Timestamp,
    since: pd.Timestamp | None = None,
) -> tuple[pd.Timestamp, bytes]:
    """Lee del tar una respuesta de la API, un archivo normal `<fin>.json.gz`, sin abrirla.

    :param since: desde cuándo graba su servidor; por defecto, `RECORDING_SINCE`.
    :returns: su `fin` y su contenido.
    :raises Suspicious: si es demasiado grande o su `fin` no puede ser.
    """
    since = since or RECORDING_SINCE
    if member.size > MAX_FILE_BYTES:
        raise Suspicious(f"{name} is {member.size} bytes")
    try:
        end = end_time(name)
    except ValueError as e:
        raise Suspicious(f"{name} has no valid end time ({e})") from e
    if end > now + CLOCK_MARGIN:
        raise Suspicious(
            f"{name} ends in the future (it is {now:%Y-%m-%d %H:%M} UTC here): "
            "the recorder refuses to record with a wrong clock"
        )
    if end < since:
        raise Suspicious(f"{name} ends before the recorder existed ({since:%Y-%m-%d})")
    extracted = tar.extractfile(member)
    if extracted is None:  # no pasa con un archivo normal
        raise Suspicious(f"cannot read {name}")
    return end, extracted.read()


def read_mark(tar: tarfile.TarFile, member: tarfile.TarInfo, name: str) -> bytes:
    """Lee una hora sellada del mark del tar, comprobando su nombre, su tipo y su gzip.

    Solo lo que un grabador honrado cumple siempre: su JSON no se abre (es la copia cruda; la
    ingesta del mark lo juzgará), y las horas de su nombre tienen que ser fechas, pero no se
    comparan con el reloj, porque el grabador del mark, a diferencia del de velas, sigue grabando
    con el reloj mal (docs/servidor.md). Su gzip, `check_mark_gzip`.

    :returns: su contenido, comprimido.
    :raises Suspicious: si no es una hora sellada válida.
    """
    match = MARK_NAME.fullmatch(name)
    if not (member.isfile() and match):
        kind = "file" if member.isfile() else "link, device or other non-file"
        raise Suspicious(f"unexpected member {member.name!r} ({kind})")
    if member.size > MAX_MARK_BYTES:
        raise Suspicious(f"{name} is {member.size} bytes")
    try:
        for stamp in (match["first"], match["last"]):
            pd.to_datetime(stamp, format=MARK_FORMAT, utc=True)
    except ValueError as e:
        raise Suspicious(f"{name} has no valid times ({e})") from e
    extracted = tar.extractfile(member)
    if extracted is None:  # no pasa con un archivo normal
        raise Suspicious(f"cannot read {name}")
    data = extracted.read()
    check_mark_gzip(name, data)
    return data


def check_mark_gzip(name: str, data: bytes) -> None:
    """Comprueba que una hora del mark es un gzip entero que acaba en una línea entera.

    Lo descomprime entero, por partes y con tope (`MAX_MARK_BYTES`), para comprobar su CRC.

    :raises Suspicious: si no lo es.
    """
    size, last = 0, b""
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
            while chunk := f.read(1 << 20):
                size += len(chunk)
                if size > MAX_MARK_BYTES:
                    raise Suspicious(f"{name}: more than {MAX_MARK_BYTES} bytes uncompressed")
                last = chunk[-1:]
    except (OSError, EOFError, zlib.error) as e:
        raise Suspicious(f"{name}: not a whole gzip file ({e!r:.200})") from e
    if last != b"\n":  # el grabador sella solo líneas enteras, y nunca una hora vacía
        raise Suspicious(f"{name}: empty, or its last line is cut")


def mark_span(names: Collection[str]) -> str:
    """Resume el tramo de unas horas selladas del mark: de su primera llegada a la última."""
    times = [
        pd.to_datetime(match[key], format=MARK_FORMAT, utc=True)
        for match in map(MARK_NAME.fullmatch, names)
        if match
        for key in ("first", "last")
    ]
    return f"{min(times):%Y-%m-%d %H:%M} to {max(times):%Y-%m-%d %H:%M} UTC" if times else ""


def member_data(tar_path: Path, name: str) -> bytes | None:
    """Lee de un tar ya guardado (la evidencia) el archivo grabado `name`, si lo tiene.

    Con las comprobaciones de `read_tar`: sus cabeceras, antes de abrirlo, y un archivo normal de
    hasta `MAX_FILE_BYTES`.
    """
    check_headers(tar_path)
    with tarfile.open(tar_path, "r:") as tar:
        for member in tar:
            if member.name.removeprefix("./") == name and member.isfile():
                extracted = tar.extractfile(member)
                if member.size <= MAX_FILE_BYTES and extracted is not None:
                    return extracted.read()
    return None


def check_file(
    data: bytes,
    name: str,
    interval: Interval,
    end: pd.Timestamp,
    since: pd.Timestamp | None = None,
) -> list[dict]:
    """Comprueba que `data` es una respuesta de velas de BTC en `interval` pedida en `end`.

    Lo mismo que exige el grabador antes de guardar (una lista no vacía de velas con `t` entera,
    `s` BTC y el intervalo de su carpeta), más que sean posibles: ninguna abre después de `end`,
    todas abren en una frontera del intervalo (y `T`, si viene, es su último milisegundo), en
    orden y sin repetirse (la API nunca repite una vela: con dos versiones, el cuadre podría
    mirar una y la ingesta usar otra), los precios son números positivos con el mínimo y el
    máximo envolviendo apertura y cierre, y el volumen y el número de operaciones no son
    negativos. Y lo que cabe en una respuesta (`window`): ninguna vela más vieja que eso antes
    de `end` ni antes de `since` (lo implica `end`, pero se dice). Lo que entra en
    data/raw/hyperliquid ya no sale, así que se comprueba antes.

    :param since: desde cuándo graba su servidor; por defecto, `RECORDING_SINCE`.
    :returns: las velas.
    :raises Suspicious: si no lo es.
    """
    end_ms = int(end.timestamp() * 1000)
    step_ms = int(interval.delta / pd.Timedelta("1ms"))
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
            text = f.read(MAX_JSON_BYTES + 1)
        if len(text) > MAX_JSON_BYTES:
            raise Suspicious(f"{name}: more than {MAX_JSON_BYTES} bytes uncompressed")
        candles = json.loads(text)
        if not isinstance(candles, list) or not candles:
            raise Suspicious(f"{name}: not a non-empty list of candles")
        if len(candles) > MAX_ROWS:
            raise Suspicious(f"{name}: {len(candles)} candles, more than a response holds")
        reach = window(interval)
        first_ms = max(
            int((end - reach).timestamp() * 1000),
            int(((since or RECORDING_SINCE) - reach).timestamp() * 1000),
        )
        previous = first_ms - 1
        for c in candles:
            if not (
                isinstance(c, dict)
                and type(c.get("t")) is int
                and previous < c["t"] <= end_ms
                and c["t"] % step_ms == 0
                and c.get("T", c["t"] + step_ms - 1) == c["t"] + step_ms - 1
                and c.get("s") == "BTC"
                and c.get("i") == interval.name
                and possible(c)
            ):
                raise Suspicious(f"{name}: not a possible BTC {interval.name} candle, in order, "
                                 f"in a response up to {end}: {c!r:.200}")  # fmt: skip
            previous = c["t"]
        clean_candles(candles, interval, end)
    # RecursionError: un JSON con miles de corchetes anidados.
    except (OSError, EOFError, zlib.error, ValueError, TypeError, KeyError, RecursionError) as e:
        raise Suspicious(f"{name}: not a gzipped candleSnapshot response ({e!r:.200})") from e
    return candles


def window(interval: Interval) -> pd.Timedelta:
    """Lo más atrás que llega una respuesta de `candleSnapshot` de `interval` desde su `endTime`."""
    return API_ROWS * interval.delta + API_LAG


def possible(candle: dict) -> bool:
    """Dice si los números de una vela pueden ser reales (precios, volumen y operaciones).

    Precios y volumen, como texto decimal de hasta `MAX_NUMBER_CHARS` caracteres, como los da la
    API; las operaciones, un entero.
    """
    texts = [x for k in "ohlcv" if isinstance(x := candle.get(k), str)]
    if len(texts) < 5 or not all(len(x) <= MAX_NUMBER_CHARS and NUMBER.fullmatch(x) for x in texts):
        return False
    o, h, l, c, v = (Decimal(x) for x in texts)  # noqa: E741
    n = candle.get("n", 0)
    return (
        0 < l <= min(o, c) and max(o, c) <= h and v >= 0 and type(n) is int and 0 <= n <= MAX_TRADES
    )


def save(data: bytes, target: Path) -> None:
    """Escribe `data` en `target` sin sobrescribir y a prueba de cortes (temporal, fsync y link)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp, target)  # falla si target ya existe, mientras que un rename lo pisaría
    finally:
        tmp.unlink(missing_ok=True)
    fsync_dir(target.parent)


def fsync_dir(path: Path) -> None:
    """Fuerza a disco las entradas de un directorio: un enlace nuevo solo no aguanta un apagón."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def candles(archive: Path, interval: Interval, verified: dict[str, set[int]]) -> pd.DataFrame:
    """Junta las velas de `interval` grabadas en `archive` que se cuadraron en algún pull.

    Solo esas, y cada una tal como se cuadró: de su archivo en `verified` (por archivo, las
    aperturas en ms; `ledger.first_verified` da cada vela en un solo archivo, el de su primera
    versión cuadrada). Si aun así una está en varios, gana el más reciente. La columna `file`
    dice de cuál sale cada una.
    """
    names = sorted((n for n in verified if n.startswith(f"candles/{interval.name}/")), reverse=True)
    taken: set[int] = set()
    frames = []
    for name in names:
        wanted = verified[name] - taken
        if not wanted:
            continue
        rows = json.loads(gzip.decompress((archive / name).read_bytes()))
        df = clean_candles([c for c in rows if c["t"] in wanted], interval, end_time(name))
        frames.append(df.assign(file=name))
        taken |= wanted
    if not frames:
        return clean_candles([], interval, pd.Timestamp.now(tz="UTC")).assign(file="")
    return pd.concat(frames).sort_index()


def stale(
    newest: dict[str, pd.Timestamp],
    now: pd.Timestamp,
    after: pd.Timedelta = STALE_AFTER,
    intervals: Collection[str] = RECORDED_INTERVALS,
) -> list[str]:
    """Explica qué `intervals` llevan más de `after` sin grabarse en el servidor (o nunca)."""
    return [
        f"{name}: never recorded"
        if name not in newest
        else f"{name}: last recorded {newest[name]:%Y-%m-%d %H:%M} UTC, {now - newest[name]} ago"
        for name in intervals
        if name not in newest or now - newest[name] > after
    ]
