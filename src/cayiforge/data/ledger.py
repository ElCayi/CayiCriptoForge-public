"""El registro de lo traído del servidor: qué trajo cada `--pull`, qué se cuadró y qué se rellenó.

Dos archivos en data/raw/hyperliquid a los que solo se añade, una línea JSON por suceso:

- `pulls.jsonl`: cada pull, con su hora, su evidencia (`pulls/<hora>-<sha256>.tar`, nombre y
  tamaño) y cómo acabó: `accepted`, `incomplete` o `incident` (con el motivo), o `pc_copy`, si lo
  que no cuadra es una copia del PC. De un pull
  aceptado, además, los miembros que trae y no traía el aceptado anterior (`added`: nombre,
  tamaño y sha256; también las horas del mark, que no se ingieren) y los que ya no trae
  (`removed`; nunca las del mark, que el pull solo trae recientes), así que crece en kB por pull
  aunque el tar se borre (de north, el tar solo trae lo nuevo, y lo que ya no tiene lo dice su
  manifiesto: `delta`; y en `odd`, los extras que no se importaron por su forma), y qué velas se
  cuadraron por primera vez y de qué archivo (`verified`:
  por archivo, tramos `[primera, última]` de aperturas en ms). La ingesta solo usa lo cuadrado,
  que queda fijado con el sha256 que tenía su archivo (`pinned`). También van aquí las
  revocaciones (`revoked`, `revoke_since`, que también apartan las horas del mark) y los
  archivos ignorados al desbloquear (`ignored`), y de un incidente porque un tramo no cuadra, de
  qué archivos eran sus velas (`files`).
- `fills.jsonl`: qué barras del catálogo se rellenaron con lo grabado (`filled`), con qué archivo
  y con qué pull (el que lo trajo por primera vez), y cuáles se quitaron (`unfilled`), para
  poder quitarlas tras un incidente.
"""

import json
import os
import sys
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path

import pandas as pd

from cayiforge.data.bars import INTERVALS
from cayiforge.data.recorded import END_FORMAT, FILE_NAME, Candle, end_time, is_mark

PULLS_LOG = "pulls.jsonl"
FILLS_LOG = "fills.jsonl"
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_warned: set[Path] = set()  # los registros con líneas rotas de los que ya se avisó
# Lo apartado que quema las velas que cuadró primero: ninguna otra versión las rellena. Otro
# archivo que cuadró después la misma vela pudo cuadrarla solo contra un tramo grueso, con el
# camino de dentro inventado: un atacante que provoque el incidente que lleva a ignorar el primero
# colaría el suyo, y uno que siga en el servidor tras una revocación, igual con lo traído después
# de revocar. Lo revocado también quema (Cayi, nov-2026: ante la duda, lo más pesimista).
BURNS = frozenset({"ignored", "revoked"})


def append(path: Path, record: dict) -> None:
    """Añade `record` como una línea JSON a `path`, con fsync.

    Si un corte dejó la última línea a medias, antes cierra esa línea: la rota queda sola y
    `read` la salta, en vez de pegarse a esta.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, separators=(",", ":")) + "\n"
    with open(path, "ab+") as f:
        size = f.seek(0, os.SEEK_END)
        if size:
            f.seek(size - 1)
            if f.read(1) != b"\n":
                line = "\n" + line
        f.write(line.encode())
        f.flush()
        os.fsync(f.fileno())


def read(path: Path) -> list[dict]:
    """Lee las líneas de un registro; vacío si aún no existe.

    Salta las que no se entienden: solo puede haberlas a medias, de un corte al escribirlas (el
    registro es del PC y nada más lo escribe). Avisa, una vez por proceso: si la rota era una
    revocación, se ha perdido y hay que repetirla.
    """
    if not path.exists():
        return []
    records, skipped = [], 0
    for line in path.read_text().splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            skipped += bool(line.strip())
    if skipped and path not in _warned:
        _warned.add(path)
        # Las revocaciones solo van en el de los pulls (m8 del revisor, tanda 2 de Binance).
        lost = (
            "if one was a revocation, it was lost: run that revocation again"
            if path.name == PULLS_LOG
            else "whatever they said is lost"
        )
        print(
            f"NOTE: skipped {skipped} unreadable lines in {path} (cut while writing); {lost}",
            file=sys.stderr,
        )
    return records


def ranges(values: Iterable[int], step: int) -> list[list[int]]:
    """Resume valores múltiplos de `step` en tramos seguidos `[primero, último]`."""
    spans: list[list[int]] = []
    for v in sorted(values):
        if spans and v == spans[-1][1] + step:
            spans[-1][1] = v
        else:
            spans.append([v, v])
    return spans


def expand(spans: list[list[int]], step: int) -> set[int]:
    """Deshace `ranges`."""
    return {v for first, last in spans for v in range(first, last + step, step)}


def step_of(name: str) -> int:
    """El intervalo, en ms, de un archivo grabado `candles/<intervalo>/<fin>.json.gz`."""
    match = FILE_NAME.fullmatch(name)
    if match is None:
        raise ValueError(f"not a recorded file: {name}")
    return int(INTERVALS[match["interval"]].delta / pd.Timedelta("1ms"))


def file_name(interval: str, end_ms: int) -> str:
    """El nombre del archivo grabado de `interval` pedido en `end_ms`."""
    return f"candles/{interval}/{pd.Timestamp(end_ms, unit='ms', tz='UTC'):{END_FORMAT}}.json.gz"


def accepted(archive: Path) -> Iterator[tuple[dict, dict[str, list]]]:
    """Recorre los pulls aceptados, en orden, cada uno con sus miembros (nombre: tamaño y sha256).

    Los miembros son los del pull en ese punto del recorrido: el mismo diccionario, que cambia.
    """
    known: dict[str, list] = {}
    for record in read(archive / PULLS_LOG):
        if record["event"] == "accepted":
            for name in record["removed"]:
                known.pop(name, None)
            known.update((name, [size, sha]) for name, size, sha in record["added"])
            yield record, known


def members(archive: Path) -> dict[str, list]:
    """Los miembros (nombre: tamaño y sha256) del último pull aceptado."""
    known: dict[str, list] = {}
    for _, known in accepted(archive):  # noqa: B007 (el último es el que vale)
        continue
    return dict(known)


def known(archive: Path) -> dict[str, tuple[int, str]]:
    """Todo lo que trajo algún pull aceptado (nombre: tamaño y sha256), siga o no en el servidor."""
    return {
        name: (size, sha)
        for record in read(archive / PULLS_LOG)
        if record["event"] == "accepted"
        for name, size, sha in record["added"]
    }


def odd(archive: Path) -> dict[str, tuple[int, str]]:
    """Los extras que no se importaron por su forma (nombre: tamaño y sha256)."""
    return {
        name: (size, sha)
        for record in read(archive / PULLS_LOG)
        if record["event"] == "accepted"
        for name, size, sha in record.get("odd", [])
    }


def revoked(archive: Path) -> set[str]:
    """Los archivos revocados (`revoke_since`): nunca se vuelven a usar."""
    return {
        name
        for record in read(archive / PULLS_LOG)
        if record["event"] == "revoked"
        for name in record["files"]
    }


def ignored(archive: Path) -> set[tuple[str, str]]:
    """Los archivos ignorados al desbloquear (`quarantine.unblock`): nombre y sha256.

    Ese contenido nunca se vuelve a mirar ni a usar; el mismo nombre con otro es un incidente
    (`recorded.read_tar`).
    """
    return {
        (record["file"], record["sha256"])
        for record in read(archive / PULLS_LOG)
        if record["event"] == "ignored"
    }


def checked_all(archive: Path) -> Iterator[tuple[str, str | None, set[int], str | None]]:
    """Recorre lo cuadrado en cada pull aceptado, en orden, también lo revocado o ignorado.

    :returns: el archivo, su sha256 en ese pull (None si el registro no lo tiene), las aperturas
        en ms de sus velas cuadradas y por qué ya no vale: `"revoked"`, `"ignored"` o None.
    """
    gone, skip = revoked(archive), ignored(archive)
    for record, known in accepted(archive):
        for name, spans in record["verified"].items():
            sha = known[name][1] if name in known else None
            out = "revoked" if name in gone else "ignored" if (name, sha) in skip else None
            yield name, sha, expand(spans, step_of(name)), out


def checked(archive: Path) -> Iterator[tuple[str, str | None, set[int]]]:
    """Como `checked_all`, sin lo revocado ni lo ignorado."""
    for name, sha, opens, out in checked_all(archive):
        if out is None:
            yield name, sha, opens


def verified(archive: Path) -> dict[str, set[int]]:
    """Las velas cuadradas en algún pull, por archivo (las aperturas en ms).

    Sin las revocadas ni las ignoradas.
    """
    found: dict[str, set[int]] = {}
    for name, _, opens in checked(archive):
        found.setdefault(name, set()).update(opens)
    return found


def pinned(archive: Path) -> dict[tuple[str, str], set[int]]:
    """Las velas fijadas: las cuadradas en algún pull aceptado, por archivo y su sha256 de entonces.

    Sin las revocadas ni las ignoradas. Una vela fijada que deja de cuadrar con la oficial es un
    cambio de Hyperliquid, no un incidente (`crosscheck.verify`), mientras venga del mismo
    archivo con el mismo contenido: otro con su nombre no está fijado.
    """
    found: dict[tuple[str, str], set[int]] = {}
    for name, sha, opens in checked(archive):
        if sha is not None:
            found.setdefault((name, sha), set()).update(opens)
    return found


def pinned_candles(
    pins: dict[tuple[str, str], set[int]],
    pulled: dict[str, tuple[int, str]],
    candles: dict[str, dict[int, tuple[Candle, int]]],
) -> dict[str, set[int]]:
    """De las velas de un tar, las que vienen tal como se fijaron: del mismo archivo, sin cambiar.

    :param pins: las fijadas (`pinned`).
    :param pulled: el tamaño y el sha256 de cada archivo del tar (`recorded.Pull.members`).
    :param candles: la versión de cada vela que mira el cuadre (`recorded.Pull.candles`).
    :returns: por intervalo, sus aperturas en ms.
    """
    found: dict[str, set[int]] = {}
    for interval, versions in candles.items():
        for t, (_, end_ms) in versions.items():
            name = file_name(interval, end_ms)
            if t in pins.get((name, pulled[name][1]), ()):
                found.setdefault(interval, set()).add(t)
    return found


def first_checks(archive: Path) -> Iterator[tuple[str, set[int], bool]]:
    """Recorre lo cuadrado con cada vela solo en el archivo con que se cuadró por primera vez.

    :returns: el archivo, las aperturas en ms de esas velas y si está apartado por `BURNS`.
    """
    seen: set[tuple[str, int]] = set()
    for name, _, opens, out in checked_all(archive):
        if out is not None and out not in BURNS:
            continue
        interval = name.split("/")[1]
        fresh = {t for t in opens if (interval, t) not in seen}
        seen.update((interval, t) for t in fresh)
        yield name, fresh, out is not None


def first_verified(archive: Path) -> dict[str, set[int]]:
    """Como `verified`, pero cada vela solo en el archivo con que se cuadró por primera vez.

    Es la versión que rellenó el catálogo, y la más fiable: una vela de un archivo posterior
    puede quedar ya fuera de la ventana oficial de su intervalo y cuadrarse solo contra un tramo
    grueso, mientras que la primera se cuadró, casi siempre, vela a vela. Si la primera es de un
    archivo apartado por `BURNS`, la vela se pierde: no se toma de ningún otro.
    """
    found: dict[str, set[int]] = {}
    for name, opens, burnt in first_checks(archive):
        if opens and not burnt:
            found.setdefault(name, set()).update(opens)
    return found


def burned(archive: Path) -> set[tuple[str, int]]:
    """Las velas perdidas por `BURNS` (intervalo, apertura en ms): su primera versión se apartó.

    No las rellena ningún servidor, tampoco otro con su propia versión (`ingest`).
    """
    return {
        (name.split("/")[1], t)
        for name, opens, burnt in first_checks(archive)
        if burnt
        for t in opens
    }


def record_failed(
    archive: Path,
    now: pd.Timestamp,
    evidence: Path,
    event: str,
    why: str,
    files: dict[str, list[int]] | None = None,
) -> None:
    """Anota un pull `incomplete`, `incident` o `pc_copy`.

    :param files: de un incidente porque un tramo no cuadra, sus velas por archivo (aperturas en
        ms, `crosscheck.Mismatch`): los únicos que se pueden ignorar al desbloquear.
    """
    record = {**about(now, evidence), "event": event, "reason": why}
    if files:
        record["files"] = {name: ranges(opens, step_of(name)) for name, opens in files.items()}
    append(archive / PULLS_LOG, record)


def record_accepted(
    archive: Path,
    now: pd.Timestamp,
    evidence: Path,
    pulled: dict[str, tuple[int, str]],
    sources: dict[str, dict[int, int]],
    listed: set[str] | None = None,
    marks_unread: bool = False,
    left_out: Mapping[str, tuple[int, str]] | None = None,
) -> list[str]:
    """Anota un pull aceptado: lo que cambia en sus miembros y lo que se cuadró por primera vez.

    :param pulled: el tamaño y el sha256 de cada archivo (`recorded.Pull.members`).
    :param listed: de un pull de solo lo nuevo, todo lo que el servidor dice tener
        (`recorded.Pull.listed`): entonces falta lo que no está ahí.
    :param marks_unread: de ese pull, si `listed` no trae las horas del mark porque ops no pudo
        listarlas (`recorded.Pull.marks_unread`).
    :param left_out: de ese pull, los extras que no se importan por su forma
        (`recorded.Pull.odd_about`). Los que no estaban anotados van en `odd`, que solo sale si hay.
    :param sources: por intervalo, las velas cuadradas y el `fin` del archivo del que salen
        (`crosscheck.Coverage.sources`).
    :returns: los archivos que traía el aceptado anterior y este ya no trae, ordenados. Sin las
        horas del mark, si el pull solo trae las recientes (sin `listed`) o si el servidor no
        las pudo listar: las demás siguen en `members`.
    """
    before = members(archive)
    here = set(pulled) if listed is None else listed
    marks_listed = listed is not None and not marks_unread
    removed = sorted(n for n in set(before) - here if marks_listed or not is_mark(n))
    added = [
        [name, size, sha]
        for name, (size, sha) in sorted(pulled.items())
        if before.get(name) != [size, sha]
    ]
    known = verified(archive)
    gone = revoked(archive)
    by_file: dict[str, set[int]] = {}
    for interval, opens in sources.items():
        for t, end_ms in opens.items():
            by_file.setdefault(file_name(interval, end_ms), set()).add(t)
    new = {
        name: ranges(opens - known.get(name, set()), step_of(name))
        for name, opens in sorted(by_file.items())
        if name not in gone and opens - known.get(name, set())
    }
    noted = odd(archive) if left_out else {}
    strange = [[n, *a] for n, a in sorted((left_out or {}).items()) if noted.get(n) != a]
    append(
        archive / PULLS_LOG,
        {
            **about(now, evidence),
            "event": "accepted",
            "members": len(pulled),
            "added": added,
            "removed": removed,
            "verified": new,
            **({"odd": strange} if strange else {}),
        },
    )
    return removed


def about(now: pd.Timestamp, evidence: Path) -> dict:
    """Lo común a toda línea de un pull: la hora y la evidencia."""
    return {"at": f"{now:{TIME_FORMAT}}", "tar": evidence.name, "bytes": evidence.stat().st_size}


def first_pull(archive: Path) -> dict[str, str]:
    """El tar del primer pull aceptado que trajo cada archivo, por su nombre."""
    found: dict[str, str] = {}
    for record in read(archive / PULLS_LOG):
        if record["event"] == "accepted":
            for name, _, _ in record["added"]:
                found.setdefault(name, record["tar"])
    return found


def record_fills(
    archive: Path, now: pd.Timestamp, bar_type: str, closes_by_file: dict[str, list[int]]
) -> None:
    """Anota las barras de `bar_type` rellenadas con lo grabado (cierres en ms), por archivo."""
    pulls = first_pull(archive)
    for name, closes in sorted(closes_by_file.items()):
        append(
            archive / FILLS_LOG,
            {
                "at": f"{now:{TIME_FORMAT}}",
                "event": "filled",
                "bar_type": bar_type,
                "file": name,
                "pull": pulls.get(name),
                "closes": ranges(closes, step_of(name)),
            },
        )


def files_since(archive: Path, since: pd.Timestamp) -> set[str]:
    """Los archivos que trajo por primera vez un pull aceptado desde `since`."""
    return {name for name, tar in first_pull(archive).items() if pull_time(tar) >= since}


def pull_time(tar: str) -> pd.Timestamp:
    """La hora de un pull, sacada del nombre de su evidencia `<hora>-<sha256>.tar`."""
    return end_time(tar.split("-")[0])


def fills_from(archive: Path, files: set[str]) -> dict[tuple[str, str], set[int]]:
    """Las barras del catálogo rellenadas con `files` y aún no quitadas.

    :returns: por (tipo de barra, archivo), los cierres en ms.
    """
    last: dict[tuple[str, int], str | None] = {}
    for record in read(archive / FILLS_LOG):
        name = record["file"]
        for close in expand(record["closes"], step_of(name)):
            last[(record["bar_type"], close)] = name if record["event"] == "filled" else None
    found: dict[tuple[str, str], set[int]] = {}
    for (bar_type, close), name in last.items():
        if name in files:
            found.setdefault((bar_type, name), set()).add(close)
    return found


def record_unfilled(
    archive: Path, now: pd.Timestamp, bar_type: str, name: str, closes: set[int]
) -> None:
    """Anota que se quitaron del catálogo las barras de `bar_type` rellenadas con `name`."""
    append(
        archive / FILLS_LOG,
        {
            "at": f"{now:{TIME_FORMAT}}",
            "event": "unfilled",
            "bar_type": bar_type,
            "file": name,
            "closes": ranges(closes, step_of(name)),
        },
    )


def last_incident(archive: Path) -> dict | None:
    """La línea del último pull que acabó en incidente, o None si no hay ninguno."""
    return next((r for r in reversed(read(archive / PULLS_LOG)) if r["event"] == "incident"), None)


def record_ignored(
    archive: Path, now: pd.Timestamp, name: str, size: int, sha: str, tar: str, note: str
) -> None:
    """Anota que el contenido `sha` de `name` queda ignorado, tras el incidente de `tar`."""
    append(
        archive / PULLS_LOG,
        {
            "at": f"{now:{TIME_FORMAT}}",
            "event": "ignored",
            "file": name,
            "bytes": size,
            "sha256": sha,
            "tar": tar,
            "note": note,
        },
    )


def record_revoked(archive: Path, now: pd.Timestamp, since: pd.Timestamp, files: set[str]) -> None:
    """Anota que `files` (los traídos desde `since`) quedan revocados: no se vuelven a usar."""
    append(
        archive / PULLS_LOG,
        {
            "at": f"{now:{TIME_FORMAT}}",
            "event": "revoked",
            "since": f"{since:{TIME_FORMAT}}",
            "files": sorted(files),
        },
    )
