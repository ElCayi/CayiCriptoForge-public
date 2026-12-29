"""Comprueba que ninguna distribución de uv.lock tenga menos edad que la espera de pyproject.toml.

uv aplica `exclude-newer` solo al resolver (`uv lock`, `uv add`), y `uv lock --check` acepta un
lock editado a mano si sus opciones cuadran; `uv sync --frozen` lo instala tal cual. Esto mira la
fecha de subida de cada archivo del lock, como hace pnpm con el suyo, sin red, y que todo venga
de PyPI. Los paquetes con `exclude-newer-package = { paquete = false }` (excepciones con nombre)
quedan fuera; otro valor ahí (una fecha) falla, en vez de saltarlo. Lo llama scripts/check.sh,
antes de que nada instale el lock, y por eso usa solo la biblioteca estándar:

    uv run --no-project --python '>=3.12' python -I scripts/lock_age.py

Protege de un lock legítimo que se saltó la espera (un uv viejo, otra configuración), no de una
edición maliciosa: upload-time es texto y se escribe a mano. Contra eso sirve revisar el diff de
uv.lock antes de commitearlo.
"""

import re
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

PYPI = "https://pypi.org/simple"
_UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}
_FRIENDLY = re.compile(r"(\d+)\s*(second|minute|hour|day|week)s?")
_ISO = re.compile(r"P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")


class LockFormatError(Exception):
    """El lock o la espera no tienen la forma esperada: mejor fallar que dar por bueno."""


def parse_window(value: str) -> timedelta:
    """Convierte la espera de uv ("1 week", "7 days", "P7D"…) en un intervalo.

    :raises LockFormatError: si es una fecha fija u otra forma que esto no entiende.
    """
    text = value.strip().lower()
    if m := _FRIENDLY.fullmatch(text):
        return timedelta(seconds=int(m[1]) * _UNITS[m[2]])
    if (m := _ISO.fullmatch(text.upper())) and any(m.groups()):
        weeks, days, hours, minutes, seconds = (int(g or 0) for g in m.groups())
        return timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)
    raise LockFormatError(f"exclude-newer = {value!r}: expected a duration such as '1 week'")


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def too_new(root: Path, now: datetime) -> list[str]:
    """Devuelve las distribuciones de root/uv.lock subidas dentro de la espera, una por línea.

    :raises LockFormatError: sin espera en pyproject.toml, con una excepción que no sea false, con
        un lock de otra versión, un paquete que no venga de PyPI o un archivo sin fecha de subida.
    """
    uv: dict[str, Any] = tomllib.loads((root / "pyproject.toml").read_text())
    uv = uv.get("tool", {}).get("uv", {})
    if "exclude-newer" not in uv:
        raise LockFormatError("pyproject.toml has no [tool.uv] exclude-newer")
    cutoff = now - parse_window(uv["exclude-newer"])
    exempt = set()
    for name, value in uv.get("exclude-newer-package", {}).items():
        if value is not False:
            raise LockFormatError(
                f"exclude-newer-package {name} = {value!r}: only false is checked"
            )
        exempt.add(_normalize(name))

    lock = tomllib.loads((root / "uv.lock").read_text())
    if lock.get("version") != 1:
        raise LockFormatError(f"uv.lock version {lock.get('version')!r}, expected 1")
    found = []
    for package in lock.get("package", []):
        name, version, source = package["name"], package.get("version"), package["source"]
        if "editable" in source or "virtual" in source:  # este mismo proyecto
            continue
        if source.get("registry") != PYPI:
            raise LockFormatError(f"{name}: source {source}, expected registry {PYPI}")
        if _normalize(name) in exempt:
            continue
        files = [*([package["sdist"]] if "sdist" in package else []), *package.get("wheels", [])]
        if not files or any("upload-time" not in f for f in files):
            raise LockFormatError(f"{name} {version}: a file without upload-time in uv.lock")
        newest = max(datetime.fromisoformat(f["upload-time"]) for f in files)
        if newest > cutoff:
            found.append(f"{name} {version}: uploaded {newest:%Y-%m-%d %H:%M} UTC")
    return found


def main() -> int:
    """Comprueba el proyecto del directorio actual; 0 si todo tiene la edad pedida."""
    try:
        found = too_new(Path.cwd(), datetime.now(UTC))
    except (LockFormatError, KeyError, ValueError) as e:
        print(f"lock_age: cannot check uv.lock: {e!r}", file=sys.stderr)
        return 1
    for line in found:
        print(f"lock_age: newer than exclude-newer allows: {line}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
