from pathlib import Path

from nautilus_trader.core import nautilus_pyo3
from nautilus_trader.persistence.catalog import ParquetDataCatalog

import cayiforge


def test_package_imports() -> None:
    assert cayiforge.__version__


def test_nautilus_native_extensions_load(tmp_path: Path) -> None:
    # Falla si falta el wheel o no se pueden cargar sus bibliotecas nativas (libstdc++).
    assert nautilus_pyo3.UUID4()
    assert ParquetDataCatalog(tmp_path).instruments() == []
