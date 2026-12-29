"""Los dibujos de los gráficos (Dib3, docs/panel.md, "Dibujos"), por espacio e instrumento.

Cada espacio de trabajo tiene un archivo en el estante `drawings/`, nombrado por su `id` (un UUID
que no cambia al renombrarlo) o `scratch` si no hay ninguno cargado (Esp-a), con una sección por
instrumento de Nautilus: sus dibujos, en el orden en que se pintan (el último, encima), y las
uniones de sus perfiles (Cort-a, `joins.ts`), solo los instantes, por periodo.

Se guarda por trazo y solo lo que cambió (Mz-a): la interfaz manda, por dibujo, cómo queda (o que
se borró) y la huella de cómo lo vio (`base`). Si otro (otra pestaña, otro puerto) lo cambió
entretanto, su huella ya no es esa: el servidor no aplica nada de esa petición y responde 412 con
el motivo `changed-elsewhere` y cómo está ahora cada dibujo en conflicto (Pis1). Los dibujos que
nadie más tocó no chocan nunca: la mezcla es por dibujo. El autor y las fechas los pone el servidor
según la vía de entrada, nunca lo que diga la petición (Cv-1).

Todo cambio se apunta además en un diario del espacio que solo crece (`drawings-journal/`), con su
autor, su instante, la causa (un trazo, deshacer, rehacer, copiar, importar), la huella de antes y
de después, y entero cómo quedó y cómo estaba (también lo borrado, y un espacio entero al borrarlo):
de ahí sale el historial por dibujo, y todo se puede reconstruir desde él. Se apunta antes de
guardar o de borrar: lo que no se pudo apuntar no se hace, y lo apuntado que falló lleva detrás
`aborted`.
"""

import contextlib
import hashlib
import json
import math
import os
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from cayiforge.panel import shelves

# El archivo de un espacio sin cargar (Esp-a) o el `id` de uno guardado.
SPACE = re.compile(rf"scratch|{shelves.WORKSPACE_ID.pattern}")
# Un instrumento de Nautilus (BTCUSDT-PERP.BINANCE, BTC-USD-PERP.HYPERLIQUID).
INSTRUMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
DRAWING_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
TOOL = re.compile(r"[a-z][a-z0-9-]{0,63}")
CAUSES = frozenset({"edit", "undo", "redo", "copy", "import"})
# Las herramientas que el panel sabe pintar (barra-diseno.md: las 18 menos la cruz). Una que no esté
# se guarda igual y la API la da con `supported: false`: nunca se borra por no entenderla.
TOOLS = frozenset(
    {
        "trend-line",
        "ray",
        "horizontal-line",
        "horizontal-ray",
        "vertical-line",
        "parallel-channel",
        "fib-retracement",
        "trend-based-fib-extension",
        "long-position",
        "short-position",
        "position-forecast",
        "date-and-price-range",
        "rectangle",
        "path",
        "text",
        "pin",
        "price-label",
    }
)
FORMAT_VERSION = 1
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_DRAWING_BYTES = 64 * 1024
MAX_DRAWINGS = 2000
MAX_POINTS = 64
MAX_CHANGES = 500
MAX_TEXT = 10_000
# Lo más tarde que puede caer un punto, en ms UTC: el año 9999.
MAX_MS = 253_402_300_799_999
PERIODS = frozenset({"day", "week", "month"})
# Lo que puede traer un dibujo; `author`, `created_at` y `updated_at` los pone el panel.
FIELDS = frozenset(
    {"id", "tool", "points", "style", "text", "run", "locked", "hidden", "extra", "position"}
)
# Lo más que puede ocupar una petición de cambio.
MAX_REQUEST_BYTES = 4 * 1024 * 1024

DRAWINGS = shelves.Shelf(
    dir="drawings", max_bytes=MAX_FILE_BYTES, max_items=10_000, validate=lambda _: None
)
JOURNAL_DIR = "drawings-journal"


def now_iso() -> str:
    """El instante de ahora en UTC, con milisegundos ('2026-12-18T10:00:00.000Z')."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def fingerprint(value: object) -> str:
    """La huella de `value`: sha256 de su JSON canónico (claves ordenadas, sin espacios), en hex.

    Una huella del contenido y no la fecha (Pis1): dos copias iguales dan lo mismo.
    """
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def check_space(space: str) -> None:
    """Da 400 si `space` no es `scratch` ni el `id` de un espacio (un UUID en minúsculas)."""
    if not SPACE.fullmatch(space):
        raise HTTPException(400, f"bad space {space!r}: 'scratch' or a workspace id")


def check_instrument(instrument: str) -> None:
    """Da 400 si `instrument` no tiene la forma de un instrumento de Nautilus."""
    if not INSTRUMENT.fullmatch(instrument):
        raise HTTPException(400, f"bad instrument {instrument!r}")


def finite(value: object) -> bool:
    """Si `value` es un número de verdad: ni bool, ni NaN, ni infinito."""
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def drawing_problem(d: object) -> str | None:
    """Dice qué no vale de un dibujo tal como lo manda la interfaz, o None si vale.

    Solo la forma: la herramienta puede ser una que el panel no pinte (se guarda igual).
    """
    if not isinstance(d, dict):
        return "a drawing must be an object"
    extra = set(d) - FIELDS
    if extra:
        return f"unknown fields {sorted(extra)}"
    if not isinstance(d.get("id"), str) or not DRAWING_ID.fullmatch(d["id"]):
        return "a drawing needs an 'id' of 1 to 64 letters, digits, '_' or '-'"
    if not isinstance(d.get("tool"), str) or not TOOL.fullmatch(d["tool"]):
        return "a drawing needs a 'tool' like 'trend-line'"
    points = d.get("points")
    if not isinstance(points, list) or not 1 <= len(points) <= MAX_POINTS:
        return f"a drawing needs 1 to {MAX_POINTS} points"
    for p in points:
        if not isinstance(p, dict) or set(p) != {"t", "price"}:
            return "each point is {'t': ms UTC, 'price': number}"
        t = p["t"]
        if not isinstance(t, int) or isinstance(t, bool) or not 0 <= t <= MAX_MS:
            return "a point's 't' is a whole number of ms UTC"
        if not finite(p["price"]):
            return "a point's 'price' is a finite number"
    if not isinstance(d.get("style"), dict):
        return "a drawing needs a 'style' object"
    if "text" in d and (not isinstance(d["text"], str) or len(d["text"]) > MAX_TEXT):
        return f"'text' is a string of at most {MAX_TEXT} characters"
    if "run" in d and (not isinstance(d["run"], str) or not 0 < len(d["run"]) <= 255):
        return "'run' is the name of a run"
    for flag in ("locked", "hidden"):
        if flag in d and not isinstance(d[flag], bool):
            return f"'{flag}' is true or false"
    if "extra" in d and not isinstance(d["extra"], dict):
        return "'extra' is an object"
    if "position" in d and not isinstance(d["position"], dict):
        return "'position' is an object (the box's account, risk, leverage and entry type)"
    size = len(json.dumps(d, ensure_ascii=False))
    if size > MAX_DRAWING_BYTES:
        return f"a drawing takes at most {MAX_DRAWING_BYTES} bytes"
    return None


def joins_problem(joins: object) -> str | None:
    """Dice qué no vale de las uniones de un instrumento, o None si valen.

    Un objeto `{periodo: [segundos UTC, …]}` (los cierres de periodo, joins.ts).
    """
    if not isinstance(joins, dict):
        return "'joins' is an object by period"
    for period, times in joins.items():
        if period not in PERIODS:
            return f"unknown period {period!r} in 'joins'"
        if not isinstance(times, list) or len(times) > 10_000:
            return "each period of 'joins' is a list of at most 10000 times"
        for t in times:
            if not isinstance(t, int) or isinstance(t, bool) or not 0 <= t <= MAX_MS // 1000:
                return "a join is a whole number of seconds UTC"
    return None


def empty() -> dict[str, Any]:
    """El contenido de un espacio sin dibujos."""
    return {"version": FORMAT_VERSION, "instruments": {}}


def section(content: dict[str, Any], instrument: str) -> dict[str, Any]:
    """La sección de `instrument` en `content` (sin dibujos ni uniones si no la hay)."""
    found = content["instruments"].get(instrument)
    return found if isinstance(found, dict) else {"drawings": [], "joins": {}}


def shown(d: dict[str, Any]) -> dict[str, Any]:
    """Un dibujo como lo da la API: tal cual, con su huella y si el panel sabe pintarlo."""
    return {**d, "fingerprint": fingerprint(d), "supported": d.get("tool") in TOOLS}


def section_view(sec: dict[str, Any]) -> dict[str, Any]:
    """Una sección como la da la API: los dibujos con su huella, las uniones y la huella de todo."""
    drawings = [shown(d) for d in sec.get("drawings", [])]
    joins = sec.get("joins", {})
    return {
        "fingerprint": fingerprint(sec),
        "drawings": drawings,
        "joins": joins,
        "joins_fingerprint": fingerprint(joins),
        "unsupported": sum(1 for d in drawings if not d["supported"]),
    }


def conflicts_with(
    drawings: list[dict[str, Any]],
    changes: list[dict[str, Any]],
    old_joins: dict[str, Any],
    joins: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Los cambios que chocan con lo guardado (Pis1): su `base` ya no es la huella de ahora.

    Cada dibujo en conflicto va con cómo está ahora (`current`, None si ya no está); las uniones,
    con `id` None y las de ahora. Vacío si nada choca.
    """
    by_id = {d["id"]: d for d in drawings}
    found: list[dict[str, Any]] = []
    for ch in changes:
        current = by_id.get(ch["id"])
        seen = fingerprint(current) if current is not None else None
        if seen != ch["base"]:
            found.append({"id": ch["id"], "current": current and shown(current)})
    if joins is not None and fingerprint(old_joins) != joins["base"]:
        found.append({"id": None, "joins": old_joins})
    return found


def apply_changes(
    drawings: list[dict[str, Any]], changes: list[dict[str, Any]], author: str, at: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Aplica `changes` a `drawings`: da los dibujos que quedan y las entradas de su diario.

    Uno nuevo va al final (se pinta encima) con `author` y `at` de creación; uno que cambia
    conserva los suyos y solo cambia `updated_at`. Cada entrada lleva, enteros, cómo quedó y cómo
    estaba.
    """
    entries: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {d["id"]: d for d in drawings}
    order = [d["id"] for d in drawings]
    for ch in changes:
        before = by_id.get(ch["id"])
        after = ch["drawing"]
        if after is not None:
            after = {
                **after,
                "author": before["author"] if before else author,
                "created_at": before["created_at"] if before else at,
                "updated_at": at,
            }
            if before is None:
                order.append(ch["id"])
            by_id[ch["id"]] = after
        elif before is not None:
            del by_id[ch["id"]]
            order.remove(ch["id"])
        else:
            # Borrar uno que nunca llegó a guardarse (dibujar y borrar antes de mandarlo): nada
            # cambia y nada se apunta.
            continue
        op = "create" if before is None else "delete" if after is None else "update"
        entries.append(
            {
                "op": op,
                "id": ch["id"],
                "before": before and fingerprint(before),
                "after": after and fingerprint(after),
                "drawing": after,
                # Lo de antes, entero: un borrado o un cambio se reconstruye leyendo solo el
                # diario.
                "previous": before,
            }
        )
    return [by_id[i] for i in order], entries


class Store:
    """El estante de los dibujos en `root`: leer, cambiar por dibujo y borrar un espacio."""

    def __init__(self, root: Path) -> None:
        """El estante cuelga de `root`, como los demás (shelves.py)."""
        self.root = root

    def base(self) -> Path:
        """La carpeta del estante, creada si hace falta (nunca un symlink)."""
        base = shelves.folder(self.root, DRAWINGS)
        base.mkdir(exist_ok=True)
        return base

    @contextlib.contextmanager
    def locked(self) -> Iterator[Path]:
        """Toma el cerrojo del estante (entre procesos y entre hilos) y da su carpeta."""
        base = self.base()
        with shelves.lock(base):
            yield base

    def read(self, space: str) -> dict[str, Any]:
        """El contenido del espacio `space` (vacío si aún no tiene dibujos)."""
        check_space(space)
        base = shelves.folder(self.root, DRAWINGS)
        if not base.is_dir():
            return empty()
        path = shelves.item_path(base, space)
        if not path.is_file():
            return empty()
        content = json.loads(shelves.read(self.root, DRAWINGS, space))
        if content.get("version") != FORMAT_VERSION or not isinstance(
            content.get("instruments"), dict
        ):
            raise HTTPException(500, f"drawings of {space}: unknown format")
        return content

    def view(self, space: str, instrument: str | None = None) -> dict[str, Any]:
        """Lo que da la API: el espacio entero o la sección de un instrumento, con sus huellas."""
        content = self.read(space)
        if instrument is not None:
            check_instrument(instrument)
            sec = section(content, instrument)
            return {"space": space, "instrument": instrument, **section_view(sec)}
        instruments = {name: section_view(sec) for name, sec in content["instruments"].items()}
        return {
            "space": space,
            "fingerprint": fingerprint(content),
            "instruments": instruments,
            "count": sum(len(s["drawings"]) for s in instruments.values()),
        }

    def change(
        self,
        space: str,
        instrument: str,
        request: object,
        author: str,
    ) -> tuple[int, dict[str, Any]]:
        """Aplica los cambios de `request` a la sección de `instrument`: todos o ninguno.

        `request` es `{"cause", "changes": [{"id", "base", "drawing"}], "joins"?: {"base",
        "value"}}`: cada `drawing` es cómo queda (null, borrado) y `base` la huella con que lo vio
        la interfaz (null, no existía). Devuelve (200, las huellas nuevas) o, si alguno cambió en
        otro sitio, (412, cómo está cada uno de esos ahora), sin escribir nada.
        """
        check_space(space)
        check_instrument(instrument)
        cause, changes, joins = parse_change(request)
        with self.locked() as base:
            content = self.read(space)
            sec = section(content, instrument)
            old_drawings: list[dict[str, Any]] = list(sec.get("drawings", []))
            old_joins = sec.get("joins", {})
            conflicts = conflicts_with(old_drawings, changes, old_joins, joins)
            if conflicts:
                return 412, {
                    "detail": "changed elsewhere since this page read it",
                    "conflicts": conflicts,
                }
            at = now_iso()
            drawings, entries = apply_changes(old_drawings, changes, author, at)
            if len(drawings) > MAX_DRAWINGS:
                raise HTTPException(409, f"at most {MAX_DRAWINGS} drawings per instrument")
            new_sec = {"drawings": drawings, "joins": joins["value"] if joins else old_joins}
            if joins is not None and joins["value"] != old_joins:
                entries.append(
                    {
                        "op": "joins",
                        "before": fingerprint(old_joins),
                        "after": fingerprint(joins["value"]),
                        "joins": joins["value"],
                        "previous": old_joins,
                    }
                )
            if new_sec["drawings"] or new_sec["joins"]:
                content["instruments"][instrument] = new_sec
            else:
                content["instruments"].pop(instrument, None)
            data = encode(content)
            journaled = [
                {"at": at, "author": author, "cause": cause, "instrument": instrument, **e}
                for e in entries
            ]
            # Primero el diario: si no se puede apuntar, no se guarda.
            self.journal(space, journaled)
            with self.aborted_if_failing(space, len(journaled), author):
                write(shelves.item_path(base, space), data)
        view = section_view(new_sec)
        return 200, {
            "space": space,
            "instrument": instrument,
            "fingerprint": view["fingerprint"],
            "drawings": {
                ch["id"]: next(
                    (d["fingerprint"] for d in view["drawings"] if d["id"] == ch["id"]), None
                )
                for ch in changes
            },
            "joins_fingerprint": view["joins_fingerprint"],
        }

    def delete(self, space: str, if_match: str | None, author: str) -> None:
        """Borra los dibujos del espacio `space` (Esp-c), si su huella es `if_match`.

        Sin `if_match`, 428: borrar exige decir qué se vio, para no llevarse lo que otro dibujó
        entretanto. Si no casa, 412 `changed-elsewhere`. El diario se queda: solo crece.
        """
        check_space(space)
        if if_match is None:
            raise HTTPException(428, "deleting drawings needs If-Match")
        with self.locked() as base:
            content = self.read(space)
            if f'"{fingerprint(content)}"' != if_match:
                raise shelves.changed_elsewhere(f"the drawings of {space}")
            counts = {k: len(v.get("drawings", [])) for k, v in content["instruments"].items()}
            entry = {
                "at": now_iso(),
                "author": author,
                "cause": "edit",
                "op": "delete-space",
                "counts": counts,
                # Entero, con las uniones: borrar un espacio (Delete, o pisarlo con Save as…) se
                # reconstruye desde el diario.
                "content": content,
            }
            # Primero el diario: si no se puede apuntar, no se borra.
            self.journal(space, [entry])
            with self.aborted_if_failing(space, 1, author):
                write(shelves.item_path(base, space), None)

    @contextlib.contextmanager
    def aborted_if_failing(self, space: str, count: int, author: str) -> Iterator[None]:
        """Si falla lo de dentro, apunta que las `count` entradas de antes no se hicieron.

        El cerrojo del estante va tomado, así que esas son justo las últimas `count` líneas del
        diario. Si tampoco se puede apuntar esto (el disco, lleno), se ve igual: la huella de lo
        guardado no es la `after` de esas entradas, sino su `before`.
        """
        try:
            yield
        except Exception as e:
            if count:
                with contextlib.suppress(OSError, HTTPException):
                    aborted = {"at": now_iso(), "author": author, "op": "aborted", "entries": count}
                    self.journal(space, [{**aborted, "detail": f"{type(e).__name__}: {e}"}])
            raise

    def journal_file(self, space: str) -> Path:
        """El diario del espacio, con su carpeta creada; 403 si la carpeta es un symlink."""
        folder = self.root / JOURNAL_DIR
        if os.path.lexists(folder) and (folder.is_symlink() or not folder.is_dir()):
            raise HTTPException(403, f"refused: {JOURNAL_DIR}/ is a symlink or not a folder")
        folder.mkdir(exist_ok=True)
        return folder / f"{space}.jsonl"

    def journal(self, space: str, entries: list[dict[str, Any]]) -> None:
        """Añade `entries` al diario del espacio, una línea JSON cada una, con fsync."""
        if not entries:
            return
        path = self.journal_file(space)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def history(self, space: str) -> list[dict[str, Any]]:
        """El diario del espacio, de lo más viejo a lo más nuevo (vacío si no hay)."""
        check_space(space)
        path = self.root / JOURNAL_DIR / f"{space}.jsonl"
        if not path.is_file() or path.is_symlink():
            return []
        with path.open(encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]


def encode(content: dict[str, Any]) -> bytes | None:
    """Los bytes del archivo de un espacio (None si se quedó vacío, y se borra), o 413.

    Antes de apuntar nada: lo que no cabe no llega al diario.
    """
    if not content["instruments"]:
        return None
    text = json.dumps(content, indent=1, ensure_ascii=False, allow_nan=False) + "\n"
    data = text.encode()
    if len(data) > MAX_FILE_BYTES:
        raise HTTPException(413, f"the drawings of a workspace take at most {MAX_FILE_BYTES} bytes")
    return data


def write(path: Path, data: bytes | None) -> None:
    """Escribe `data` en `path` de forma atómica, o borra `path` si `data` es None."""
    if data is None:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
    else:
        shelves.replace_atomically(path, data)


def parse_change(
    request: object,
) -> tuple[str, list[dict[str, Any]], dict[str, Any] | None]:
    """Comprueba una petición de cambio; da (causa, cambios, uniones o None) o 400."""
    if not isinstance(request, dict):
        raise HTTPException(400, "a change is a JSON object")
    cause = request.get("cause", "edit")
    if cause not in CAUSES:
        raise HTTPException(400, f"'cause' is one of {sorted(CAUSES)}")
    changes = request.get("changes", [])
    if not isinstance(changes, list) or len(changes) > MAX_CHANGES:
        raise HTTPException(400, f"'changes' is a list of at most {MAX_CHANGES}")
    seen: set[str] = set()
    for ch in changes:
        if not isinstance(ch, dict) or set(ch) != {"id", "base", "drawing"}:
            raise HTTPException(400, "each change is {'id', 'base', 'drawing'}")
        if not isinstance(ch["id"], str) or not DRAWING_ID.fullmatch(ch["id"]) or ch["id"] in seen:
            raise HTTPException(400, "each change names a different drawing by its 'id'")
        seen.add(ch["id"])
        if ch["base"] is not None and not isinstance(ch["base"], str):
            raise HTTPException(400, "'base' is the drawing's fingerprint, or null")
        if ch["drawing"] is not None:
            problem = drawing_problem(ch["drawing"])
            if problem:
                raise HTTPException(400, problem)
            if ch["drawing"]["id"] != ch["id"]:
                raise HTTPException(400, "a change's 'id' is its drawing's")
    joins = request.get("joins")
    if joins is not None:
        if not isinstance(joins, dict) or set(joins) != {"base", "value"}:
            raise HTTPException(400, "'joins' is {'base', 'value'}")
        problem = joins_problem(joins["value"])
        if problem:
            raise HTTPException(400, problem)
    return cause, changes, joins
