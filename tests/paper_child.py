"""Lo que corre un hijo de `paper --all` en test_paper.py, sin importar ninguna estrategia.

Aparte de test_paper.py, que importa el grid: el hijo lo cargaría sin tomar su hash, y la pasada
se negaría por eso y no por lo que prueba el test.
"""

import os
from pathlib import Path

import pandas as pd

from cayiforge.backtest import paper

DIES = "CAYIFORGE_TEST_DIES"  # el id del papel cuyo proceso muere de golpe


def dies_for_one(
    paper_id: str, now: pd.Timestamp | None, repo: Path | None
) -> tuple[str | None, list[str]]:
    """Hace `paper.one`, salvo para el papel de DIES: su proceso muere de golpe (sin memoria)."""
    if paper_id == os.environ.get(DIES):
        os._exit(9)
    return paper.one(paper_id, now, repo)
