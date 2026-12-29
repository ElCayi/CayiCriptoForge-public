"""Lee src/cayiforge/panel/glossary.md como {término: explicación}, para la ayuda del panel.

Cada entrada es un punto de lista que empieza con el término en negrita y acabado en punto
(`- **Funding.** Pago periódico…`), y sigue en las líneas sangradas de debajo. Los enlaces se
quedan en su texto, porque la ayuda no los puede abrir.
"""

import re
from pathlib import Path

ENTRY = re.compile(r"- \*\*(.+?)\.\*\* (.*)")
LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")


def read(path: Path) -> dict[str, str]:
    """Devuelve las entradas del glosario en orden; vacío si el archivo no existe."""
    if not path.is_file():
        return {}
    entries: dict[str, str] = {}
    term = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if entry := ENTRY.fullmatch(line):
            term = entry[1]
            entries[term] = entry[2]
        elif term and line.startswith("  ") and line.strip():
            entries[term] += " " + line.strip()
        else:
            term = None
    return {t: LINK.sub(r"\1", text).replace("**", "") for t, text in entries.items()}
