"""Comprueba que todo paquete de un Cargo.lock venga de crates.io y tenga al menos 7 días.

Hermano de `lock_age.py`, para el Rust de `server/<proyecto>/`. Cargo.lock no trae fechas, así
que cada proyecto lleva al lado `crates-age.toml`, con la fecha de publicación (`created_at` de
crates.io) y el checksum de cada versión del lock. Sin red, esto exige de cada paquete del lock
(también los que solo entran por `cfg(any())`: no se compilan, pero se descargan), salvo el del
propio proyecto, el único sin `source`:

- que venga de crates.io, con su checksum;
- que tenga entrada en `crates-age.toml`, con el mismo checksum que el lock;
- que se publicara hace al menos `WAIT`.

Además, que `crates-age.toml` no liste nada que no esté en el lock, que cada dependencia de
`Cargo.toml` sea una versión exacta (`"=x.y.z"`, sin tabla: las features no se ven en el lock, y
una como `raw_value` cambiaría el código que se compila sin que nada más lo note), y que no haya
ningún Cargo.lock del repo fuera de `server/*/`. Lo llama scripts/check.sh con solo la biblioteca
estándar:

    uv run --no-project --python '>=3.12' python -I scripts/cargo_lock_age.py

`--record` (con red, a mano y al cambiar el lock) reescribe `crates-age.toml` con lo que dice
`https://crates.io/api/v1/crates/<nombre>/<versión>`; se niega si crates.io da otro checksum o la
versión está retirada (yanked). Como en `lock_age`, la fecha es texto que se puede editar a mano:
contra eso, revisar el diff de Cargo.lock y de `crates-age.toml` antes de commitearlo.
"""

import argparse
import json
import re
import subprocess
import sys
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
API = "https://crates.io/api/v1/crates"
WAIT = timedelta(days=7)  # la misma espera que `exclude-newer` de pyproject.toml
AGES = "crates-age.toml"
# crates.io pide un User-Agent que identifique al cliente; uno genérico, sin datos de nadie.
USER_AGENT = "cargo_lock_age/1 (crate age check; stdlib urllib)"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_VERSION = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]+)?")
_CHECKSUM = re.compile(r"[0-9a-f]{64}")
_EXACT = re.compile(r"=\d+\.\d+\.\d+")
# Las tablas de Cargo.toml que cambian de dónde sale una crate: aquí no van.
_REDIRECTS = ("patch", "replace")
# Lo que cambia qué se compila sin que el lock lo enseñe: `[features]` puede activar las de una
# dependencia ("serde_json/raw_value"), y `[workspace]` heredar dependencias con otra forma.
_HIDDEN = ("features", "workspace")

type Fetch = Callable[[str, str], dict[str, Any]]


class CargoLockError(Exception):
    """El lock o `crates-age.toml` no tienen la forma esperada: mejor fallar que dar por bueno."""


def manifest(project: Path) -> str:
    """Comprueba `project/Cargo.toml` y devuelve el nombre del paquete.

    Cada dependencia (también de desarrollo, de compilación o de una plataforma) tiene que ser un
    texto con una versión exacta, `"=x.y.z"`: una tabla podría pedir features, una ruta o un git
    que el lock no enseña igual. Y nada de `[patch]`, `[replace]`, `[features]` ni `[workspace]`.

    :raises CargoLockError: si no es así.
    """
    toml = tomllib.loads((project / "Cargo.toml").read_text())
    name = toml.get("package", {}).get("name")
    if not isinstance(name, str):
        raise CargoLockError("Cargo.toml: no [package] name")
    for key in _REDIRECTS:
        if key in toml:
            raise CargoLockError(f"Cargo.toml: [{key}] changes where crates come from")
    for key in _HIDDEN:
        if key in toml:
            raise CargoLockError(f"Cargo.toml: [{key}] can change what is built unseen in the lock")
    tables = [("", toml)] + [
        (f"target.{target}.", value) for target, value in toml.get("target", {}).items()
    ]
    for prefix, table in tables:
        for kind in ("dependencies", "dev-dependencies", "build-dependencies"):
            for dep, spec in table.get(kind, {}).items():
                if not (isinstance(spec, str) and _EXACT.fullmatch(spec)):
                    raise CargoLockError(
                        f'Cargo.toml: {prefix}{kind}.{dep} = {spec!r}, expected "=x.y.z"'
                    )
    return name


def locked(project: Path) -> list[tuple[str, str, str]]:
    """Lee de `project/Cargo.lock` los paquetes con `source`: (nombre, versión, checksum).

    El único paquete sin `source` es el propio proyecto (el de su Cargo.toml): uno de ruta sería
    código que no se comprueba aquí.

    :raises CargoLockError: con otra versión de lock, un paquete sin `source` que no sea el
        proyecto, un source que no sea crates.io, un nombre o una versión raros, o un checksum que
        falte o no sea un sha256.
    """
    own = manifest(project)
    lock = tomllib.loads((project / "Cargo.lock").read_text())
    if lock.get("version") not in (3, 4):
        raise CargoLockError(f"Cargo.lock version {lock.get('version')!r}, expected 3 or 4")
    found = []
    roots = []
    for package in lock.get("package", []):
        name, version = package.get("name"), package.get("version")
        if "source" not in package:
            roots.append(name)
            continue
        label = f"{name} {version}"
        if package["source"] != CRATES_IO:
            raise CargoLockError(f"{label}: source {package['source']!r}, expected {CRATES_IO}")
        if not (isinstance(name, str) and _NAME.fullmatch(name)):
            raise CargoLockError(f"{name!r}: not a crates.io name")
        if not (isinstance(version, str) and _VERSION.fullmatch(version)):
            raise CargoLockError(f"{name} {version!r}: not a version")
        checksum = package.get("checksum")
        if not (isinstance(checksum, str) and _CHECKSUM.fullmatch(checksum)):
            raise CargoLockError(f"{label}: no sha256 checksum in Cargo.lock")
        found.append((name, version, checksum))
    if roots != [own]:
        raise CargoLockError(f"packages without source {roots!r}, expected only {own!r}")
    return found


def ages(project: Path) -> dict[tuple[str, str], tuple[datetime, str]]:
    """Lee `crates-age.toml`: por (nombre, versión), su `created_at` y su checksum.

    :raises CargoLockError: si falta, si una entrada está repetida o le falta un campo, o si la
        fecha no tiene zona.
    """
    path = project / AGES
    if not path.exists():
        raise CargoLockError(f"{path} is missing; write it with --record")
    found: dict[tuple[str, str], tuple[datetime, str]] = {}
    for entry in tomllib.loads(path.read_text()).get("crate", []):
        try:
            key = (entry["name"], entry["version"])
            created, checksum = datetime.fromisoformat(entry["created_at"]), entry["checksum"]
        except (KeyError, TypeError, ValueError) as e:
            raise CargoLockError(f"{AGES}: bad entry {entry!r}: {e!r}") from e
        if created.tzinfo is None:
            raise CargoLockError(f"{AGES}: {key[0]} {key[1]} created_at has no time zone")
        if key in found:
            raise CargoLockError(f"{AGES}: {key[0]} {key[1]} is listed twice")
        found[key] = (created, checksum)
    return found


def problems(project: Path, now: datetime) -> list[str]:
    """Devuelve lo que falla en `project`, una línea por paquete; vacía si todo está bien.

    :raises CargoLockError: si el lock o `crates-age.toml` no tienen la forma esperada.
    """
    known = ages(project)
    found = []
    seen = set()
    for name, version, checksum in locked(project):
        seen.add((name, version))
        if (name, version) not in known:
            found.append(f"{name} {version}: not in {AGES} (record it with --record)")
            continue
        created, recorded = known[(name, version)]
        if recorded != checksum:
            found.append(f"{name} {version}: checksum {recorded} in {AGES}, {checksum} in lock")
        elif created > now - WAIT:
            when = created.astimezone(UTC)
            found.append(
                f"{name} {version}: published {when:%Y-%m-%d %H:%M} UTC, "
                f"less than {WAIT.days} days ago"
            )
    for name, version in sorted(known.keys() - seen):
        found.append(f"{name} {version}: in {AGES} but not in Cargo.lock (re-run --record)")
    return found


def fetch_crates_io(name: str, version: str) -> dict[str, Any]:
    """Pide a crates.io la versión `version` de `name` (el objeto `version` de su API)."""
    url = f"{API}/{urllib.parse.quote(name)}/{urllib.parse.quote(version)}"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)["version"]


def record(project: Path, fetch: Fetch = fetch_crates_io) -> str:
    """Reescribe `crates-age.toml` de `project` con la fecha de crates.io de cada paquete del lock.

    :returns: el texto escrito.
    :raises CargoLockError: si crates.io da otro checksum que el lock, la versión está retirada o
        la respuesta no tiene la forma esperada.
    """
    lines = [
        f"# Fecha de publicación en crates.io de cada paquete de Cargo.lock ({API}/<n>/<v>).",
        "# La escribe `python scripts/cargo_lock_age.py --record`; la lee check.sh (sin red).",
        "",
    ]
    for name, version, checksum in sorted(locked(project)):
        info = fetch(name, version)
        if info.get("crate") != name or info.get("num") != version:
            raise CargoLockError(f"{name} {version}: crates.io answered for something else")
        if info.get("yanked"):
            raise CargoLockError(f"{name} {version}: yanked on crates.io")
        if info.get("checksum") != checksum:
            raise CargoLockError(
                f"{name} {version}: crates.io checksum {info.get('checksum')!r}, lock {checksum}"
            )
        created = info.get("created_at")
        if not isinstance(created, str) or datetime.fromisoformat(created).tzinfo is None:
            raise CargoLockError(f"{name} {version}: bad created_at {created!r}")
        lines += [
            "[[crate]]",
            f'name = "{name}"',
            f'version = "{version}"',
            f'created_at = "{created}"',
            f'checksum = "{checksum}"',
            "",
        ]
    text = "\n".join(lines)
    (project / AGES).write_text(text)
    return text


def projects(root: Path) -> list[Path]:
    """Devuelve los proyectos de Rust del repo: cada `server/*/` con un Cargo.lock.

    Los busca con git en todo el repo (lo commiteado y lo nuevo que no se ignora), no solo en
    `server/*/`: un lock en otro sitio no lo vería nadie.

    :raises CargoLockError: si hay un Cargo.lock fuera de `server/*/`, o `root` no es un repo.
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others",
             "--exclude-standard", "--", ":(glob)**/Cargo.lock"],
            capture_output=True, check=True, text=True,
        ).stdout  # fmt: skip
    except (OSError, subprocess.CalledProcessError) as e:
        raise CargoLockError(f"cannot list the Cargo.lock files of {root} with git: {e}") from e
    found = set()
    for name in filter(None, out.split("\0")):
        parts = Path(name).parts
        if len(parts) != 3 or parts[0] != "server":
            raise CargoLockError(f"{name}: a Cargo.lock outside server/*/ (move it there)")
        found.add(root / parts[0] / parts[1])
    return sorted(found)


def main(argv: list[str] | None = None) -> int:
    """Comprueba (o, con `--record`, apunta) los proyectos dados o todos los del repo."""
    parser = argparse.ArgumentParser(
        description="Check the age of every crate in the Cargo.lock files."
    )
    parser.add_argument("--record", action="store_true", help="write crates-age.toml (network)")
    parser.add_argument("projects", nargs="*", type=Path, help="default: server/*/ with a lock")
    args = parser.parse_args(argv)
    try:
        dirs = args.projects or projects(Path.cwd())
    except CargoLockError as e:
        print(f"cargo_lock_age: {e}", file=sys.stderr)
        return 1
    if not dirs:  # cero proyectos sería un aprobado mudo: desde otra carpeta, o sin el lock
        print(f"cargo_lock_age: no Cargo.lock under {Path.cwd()}/server/*/", file=sys.stderr)
        return 1
    failed = False
    packages = 0
    for project in dirs:
        try:
            if args.record:
                record(project)
                print(f"cargo_lock_age: wrote {project / AGES}")
            packages += len(locked(project))
            for line in problems(project, datetime.now(UTC)):
                print(f"cargo_lock_age: {project}: {line}", file=sys.stderr)
                failed = True
        except (CargoLockError, OSError, KeyError, ValueError) as e:
            print(f"cargo_lock_age: cannot check {project}: {e!r}", file=sys.stderr)
            failed = True
    if not failed:
        counted = f"{packages} package{'' if packages == 1 else 's'} in {len(dirs)} project"
        print(f"cargo_lock_age: {counted}{'' if len(dirs) == 1 else 's'}, all old enough")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
