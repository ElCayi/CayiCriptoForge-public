"""Almacén de resultados: un directorio por ejecución, más un índice de todas.

    runs/<run_id>/
        config.json    config resuelta, con todos los defectos; `run` la acepta para repetirla
        run.json       procedencia: commit de git (y git.diff de los archivos con seguimiento si
                       el árbol tenía cambios; los archivos sin seguimiento, solo por nombre),
                       versiones, sha256 de cada archivo del catálogo leído y de lo que se leyó
                       de ellos (`data_read_sha256`), registro de pruebas donde quedó apuntado
                       (`trials`), liquidación
        metrics.json   dict plano, ver metrics.py
        equity.parquet una fila por barra: precio, posición, equity, nocional, exposición, márgenes
                       y distancia a la liquidación (al cierre y al peor precio)
        trades.parquet una fila por ciclo de posición, con su PnL, MAE y MFE
        fills.parquet  todos los fills
        funding.parquet todos los pagos de funding sobre una posición abierta (`proxy`: no es
                       de Hyperliquid)
    runs/index.parquet una fila por ejecución: identidad, campos principales de la config,
                       parámetros de la estrategia como columnas param_<nombre> y todas las métricas

Los directorios de ejecución son la fuente de verdad; el índice se reconstruye a partir de ellos
tras cada ejecución (y con `python -m cayiforge.backtest index`), así que borrar un directorio y
reconstruir la olvida.
"""

import fcntl
import hashlib
import json
import os
import platform
import subprocess
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds

if TYPE_CHECKING:  # el runner importa el registro de pruebas, que importa este módulo
    from cayiforge.backtest.runner import Result

REPO = Path(__file__).resolve().parents[3]
TABLES = ("equity", "trades", "fills", "funding")


def save(runs_dir: Path, result: "Result", metrics: dict, index: bool = True) -> Path:
    """Guarda una ejecución en un directorio nuevo de `runs_dir` y reconstruye el índice.

    :param index: False para no reconstruirlo (un barrido lo hace una vez, al final).
    :returns: el directorio de la ejecución.
    """
    cfg, run_id, started = result.config, result.run_id, result.started
    tmp = runs_dir / f".{run_id}.partial"
    tmp.mkdir(parents=True)
    git = git_state()
    if git["dirty"]:
        (tmp / "git.diff").write_text(git_diff())
    write_json(tmp / "config.json", cfg.to_dict())
    write_json(
        tmp / "run.json",
        {
            "run_id": run_id,
            "name": cfg.name,
            "created_at": started.isoformat(),
            "duration_s": round((pd.Timestamp.now(tz="UTC") - started).total_seconds(), 2),
            "git": git,
            "versions": {
                "cayiforge": version("cayiforge"),
                "nautilus_trader": version("nautilus_trader"),
                "python": platform.python_version(),
            },
            "data": result.data,
            "data_read_sha256": result.data_read_sha256,
            "trials": result.registry,
            "liquidation": result.liquidation,
            "warnings": result.warnings,
        },
    )
    write_json(tmp / "metrics.json", metrics)
    for name in TABLES:
        getattr(result, name).to_parquet(tmp / f"{name}.parquet", index=False)
    for name, table in result.tables.items():
        table.to_parquet(tmp / f"{name}.parquet", index=False)
    run_dir = runs_dir / run_id
    tmp.rename(run_dir)  # un directorio de ejecución o está completo o no existe
    if index:
        rebuild_index(runs_dir)
    return run_dir


def rebuild_index(runs_dir: Path) -> pd.DataFrame:
    """Reconstruye runs/index.parquet a partir de los directorios de ejecución."""
    runs_dir.mkdir(parents=True, exist_ok=True)
    with open(runs_dir / ".index.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # dos ejecuciones que acaban a la vez escriben por turnos
        dirs = [d for d in sorted(runs_dir.iterdir()) if not d.name.startswith(".")]
        rows = [index_row(d) for d in dirs if (d / "run.json").exists()]
        index = pd.DataFrame(rows)
        tmp = runs_dir / ".index.parquet.tmp"
        index.to_parquet(tmp, index=False)
        os.replace(tmp, runs_dir / "index.parquet")
    return index


def index_row(run_dir: Path) -> dict:
    """Construye la fila del índice de una ejecución a partir de sus JSON.

    Sin el estado de git (un run.json que no lo trae), commit y cambios quedan en None.
    """
    run = json.loads((run_dir / "run.json").read_text())
    cfg = json.loads((run_dir / "config.json").read_text())
    git = run.get("git") or {}
    return {
        "run_id": run["run_id"],
        "name": run["name"],
        "created_at": pd.Timestamp(run["created_at"]),
        "git_commit": git.get("commit"),
        "git_dirty": git.get("dirty"),
        "strategy": cfg["strategy"]["path"],
        **{f"param_{k}": scalar(v) for k, v in sorted(cfg["strategy"]["params"].items())},
        "instrument": cfg["data"]["instrument"],
        "bar": cfg["data"]["bar"],
        **{
            k: v
            for k, v in json.loads((run_dir / "metrics.json").read_text()).items()
            if k not in RETIRED_METRICS
        },
    }


# Métricas de versiones anteriores que ya no se calculan o cambiaron de significado (la tasa fija
# asumida dio paso al proxy de Binance). Fuera del índice, para no mezclarlas con las actuales.
RETIRED_METRICS = {"funding_assumed", "funding_assumed_share", "over_leverage_bars"}


def scalar(v: object) -> object:
    """Pasa a texto JSON los parámetros que son listas o tablas, para que quepan en el índice."""
    return json.dumps(v, sort_keys=True) if isinstance(v, list | dict) else v


def load_index(runs_dir: Path) -> pd.DataFrame:
    """Lee el índice, o lo construye si aún no existe."""
    path = runs_dir / "index.parquet"
    return pd.read_parquet(path) if path.exists() else rebuild_index(runs_dir)


def git_state() -> dict:
    """Devuelve el commit, si el árbol tenía cambios y los nombres de los archivos sin seguimiento.

    Nunca su contenido: pueden ser secretos. Los nombres, separados por NUL (`-z`): sin él, git
    pone entre comillas y escapa los que llevan tildes, y no casarían con ninguna ruta.
    """
    try:
        status = git("status", "--porcelain")
        listed = git("ls-files", "-z", "--others", "--exclude-standard")
        untracked = [name for name in listed.split("\0") if name]
        return {"commit": git("rev-parse", "HEAD"), "dirty": bool(status), "untracked": untracked}
    except (OSError, subprocess.CalledProcessError):
        return {"commit": None, "dirty": None, "untracked": []}


def git_diff() -> str:
    """Devuelve los cambios en los archivos con seguimiento desde el commit."""
    return git("diff", "HEAD") + "\n"


def git(*args: str, repo: Path | None = None) -> str:
    """Ejecuta git en `repo` (por defecto, REPO: la raíz de este checkout) y devuelve su salida."""
    cwd = repo or REPO  # leído al llamar, no al definir: los tests cambian REPO
    run = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return run.stdout.strip()


def main_worktree(repo: Path) -> Path:
    """Devuelve el worktree principal del repo de `repo` (él mismo si no es un worktree).

    Sin git, o fuera de un repo, `repo`.
    """
    try:
        listing = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return repo
    # La primera entrada es siempre el worktree principal.
    return Path(listing.splitlines()[0].removeprefix("worktree "))


def runs_location(repo: Path = REPO) -> Path:
    """Devuelve el directorio de los runs: `runs/` del worktree principal, común a todos.

    Como el registro de pruebas (trials.location): un run guardado en un worktree se borraría con
    él, y su prueba quedaría apuntada sin su directorio.
    """
    return main_worktree(repo) / "runs"


def fingerprint(path: Path) -> dict:
    """Calcula la huella de un archivo: ruta (relativa al repo si está dentro), tamaño y sha256."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    rel = path.resolve().relative_to(REPO) if path.resolve().is_relative_to(REPO) else path
    return {"path": str(rel), "bytes": path.stat().st_size, "sha256": h.hexdigest()}


def rows_sha256(files: list[Path], column: str, first: int, last: int) -> str:
    """Calcula el sha256 de las filas de unos parquet con `column` entre `first` y `last`, ambos.

    La huella de un tramo, no del archivo: no cambia cuando la ingesta reescribe el archivo con
    filas nuevas fuera de él. Ordenadas por `column` y columna a columna, con los valores tal como
    los guarda Nautilus (los precios, en su entero de precisión fija) y sin los metadatos: da igual
    en cuántos archivos o grupos de filas estén.
    """
    h = hashlib.sha256()
    if files:
        rows = ds.dataset(files, format="parquet").to_table(
            filter=(pc.field(column) >= first) & (pc.field(column) <= last)
        )
        rows = rows.sort_by(column)
        for name in rows.column_names:
            h.update(name.encode() + b"\0" + column_bytes(rows[name].combine_chunks()))
    return h.hexdigest()


def first_value(files: list[Path], column: str) -> int | None:
    """Devuelve el menor valor de `column` en unos parquet (el primer instante); None sin filas."""
    if not files:
        return None
    values = ds.dataset(files, format="parquet").to_table(columns=[column])[column].to_numpy()
    return int(values.min()) if len(values) else None


def column_bytes(values: pa.Array) -> bytes:
    """Escribe los valores de una columna de Arrow como bytes, siempre igual para los mismos.

    Las de ancho fijo (enteros, binarios fijos como los precios), en bloque, con los nulos a 0 y
    su máscara delante; las demás (binarios variables, como la tasa del funding), como JSON.
    """
    if not (pa.types.is_integer(values.type) or pa.types.is_fixed_size_binary(values.type)):
        return json.dumps(values.to_pylist(), default=bytes.hex).encode()
    valid = b""
    if values.null_count:  # lo que hay bajo un nulo es basura: se pone a 0
        valid = values.is_valid().to_numpy(zero_copy_only=False).tobytes()
        zero = 0 if pa.types.is_integer(values.type) else bytes(values.type.byte_width)
        values = values.fill_null(pa.scalar(zero, values.type))
    width = values.type.bit_width // 8
    data = values.buffers()[1]
    assert data is not None  # un array de ancho fijo siempre tiene su búfer de datos
    return valid + data[values.offset * width : (values.offset + len(values)) * width].to_pybytes()


def write_json(path: Path, obj: object) -> None:
    """Escribe `obj` como JSON indentado; lo que no sea serializable, como texto."""
    path.write_text(json.dumps(obj, indent=2, default=str) + "\n")
