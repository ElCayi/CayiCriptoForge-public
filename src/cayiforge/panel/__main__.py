"""Arranca el panel en http://127.0.0.1:<puerto>, solo para esta máquina.

    python -m cayiforge.panel [--root DIR] [--shelves-root DIR] [--trials DIR]

El puerto sale de PANEL_PORT (scripts/panel.sh lo toma del entorno o, en un worktree, de
.env.worktree) o es el 5173. `--root` es el directorio con runs/ y data/; por defecto, el worktree
principal, donde van todos los runs (store.runs_location). `--shelves-root`, dónde guarda el panel
lo suyo (workspaces/, shelves.py); por defecto, también el principal, aunque haya `--root`, y nunca
dentro de runs/, trials/, configs/ ni data/ de `--root`. Las pruebas le dan una carpeta temporal:
ningún agente escribe en los espacios de trabajo reales (docs/panel.md). `--trials`, el registro de
pruebas que enseña (uno de ejemplo, scripts/trials_demo.py); por defecto, el común. El estado
del servidor en la barra sale del badge de Healthchecks.io de la variable
CAYIFORGE_HEALTHCHECKS_BADGE (health.py); sin ella, no sale.
"""

import argparse
import os
from pathlib import Path

import uvicorn

from cayiforge.backtest.store import REPO, main_worktree
from cayiforge.panel import health, shelves
from cayiforge.panel.api import create_app
from cayiforge.panel.health import ServerHealth

# Lo que el panel juzga y nunca escribe (docs/backtest.md, garantía 5).
JUDGED = ("runs", "trials", "configs", "data")


def roots(root: Path | None, shelves_root: Path | None, repo: Path = REPO) -> tuple[Path, Path]:
    """Resuelve `--root` y `--shelves-root`: lo que no se da, el worktree principal de `repo`.

    Los dos, comunes a todos los worktrees: un run o un espacio guardado en un worktree se
    borraría con él. Sin git, o fuera de un repo, `repo`.
    """
    main = main_worktree(repo)
    return (root or main).resolve(), (shelves_root or main).resolve()


def clash(root: Path, shelves_root: Path) -> str | None:
    """Dice en qué carpeta de lo que se juzga en `root` caería un estante en `shelves_root`, o None.

    Un estante no puede caer en runs/, trials/, configs/ ni data/: ni con `--shelves-root` dentro
    de una de ellas, ni en `root` con un estante que se llamara igual.
    """
    judged = [(root / name).resolve() for name in JUDGED]
    for shelf in shelves.SHELVES.values():
        target = (shelves_root / shelf.dir).resolve()
        for path in judged:
            if target.is_relative_to(path):
                return f"{shelf.dir}/ in {shelves_root} would be inside {path}"
    return None


def main(badge_origin: str = health.ORIGIN, badge_ttl: float = health.TTL) -> None:
    """Interpreta la línea de comandos y sirve el panel hasta Ctrl-C.

    :param badge_origin: el único sitio al que se pide el badge de la variable de entorno.
    :param badge_ttl: cuánto se guarda su respuesta, en segundos. Solo la prueba de humo cambia
        los dos (scripts/smoke_panel.py, contra un Healthchecks.io falso); la línea de comandos,
        nunca.
    """
    parser = argparse.ArgumentParser(prog="python -m cayiforge.panel")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--shelves-root", type=Path)
    parser.add_argument("--trials", type=Path, help="default: the common trials registry")
    args = parser.parse_args()
    root, shelves_root = roots(args.root, args.shelves_root)
    if not shelves_root.is_dir():
        parser.error(f"--shelves-root {shelves_root} is not a folder")
    if problem := clash(root, shelves_root):
        parser.error(f"--shelves-root refused: {problem}")
    print(f"panel: runs from {root}; shelves in {shelves_root}", flush=True)
    port = int(os.environ.get("PANEL_PORT") or 5173)
    registry = args.trials.resolve() if args.trials else None
    app = create_app(
        root,
        static_dir=REPO / "web" / "dist",
        shelves_root=shelves_root,
        registry=registry,
        health=ServerHealth.from_env(origin=badge_origin, ttl=badge_ttl),
    )
    uvicorn.run(app, host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
