"""Si los cambios sin commitear de un run tocaban el código que mueve sus resultados.

Un run guarda el commit, si el árbol tenía cambios, el diff de los archivos con seguimiento
(`git.diff`) y los nombres de los archivos sin seguimiento (backtest/store.py). Aquí se mira cuáles
de esos archivos son del simulador (backtest/simulator.py), para avisar solo cuando importa:
cambios en docs, tests o la interfaz no mueven el resultado, y un aviso que sale siempre se acaba
ignorando.
"""

import re
from pathlib import Path

from cayiforge.backtest.simulator import is_simulator

# Lo que se quita de cada ruta al nombrarla en un aviso: lo comparten casi todas.
SHOWN_FROM = "src/cayiforge/"
# Archivos que se nombran en un aviso; del resto, cuántos son.
SHOWN_FILES = 4

# Los archivos de un diff de git. De uno cambiado, su cabecera, con el mismo nombre detrás de a/ y
# de b/: la retrorreferencia lo separa aunque el nombre lleve " b/". De uno movido o copiado, los
# dos nombres de sus líneas rename/copy from/to (la cabecera, con dos nombres, no se puede partir
# bien). Cada nombre, en un grupo distinto si git lo puso entre comillas (los que llevan tildes,
# comillas o caracteres de control, escapados como en C).
DIFF_FILE = re.compile(
    r'^diff --git (?:a/(.+) b/\1|"a/(.+)" "b/\2")$'
    r'|^(?:rename|copy) (?:from|to) (?:"(.+)"|(?!")(.+))$',
    re.MULTILINE,
)
# Lo que git escapa en un nombre entre comillas: \", \\, \t… y cada byte fuera de ASCII en octal.
ESCAPED = re.compile(r"\\([0-7]{3}|.)")
ESCAPES = {"a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r"}


def diff_files(diff: str) -> list[str]:
    """Devuelve los archivos que toca un diff de git, sin repetir y en orden.

    De un archivo movido, los dos nombres.
    """
    found = []
    for plain, quoted, moved_quoted, moved in DIFF_FILE.findall(diff):
        found.append(plain or moved or unquote(quoted or moved_quoted))
    return list(dict.fromkeys(found))


def unquote(name: str) -> str:
    r"""Deshace los escapes de un nombre que git puso entre comillas: se\303\261al es señal."""
    raw = bytearray()
    at = 0
    for m in ESCAPED.finditer(name):
        raw += name[at : m.start()].encode()
        code = m.group(1)
        if len(code) == 3:
            raw.append(int(code, 8))
        else:
            raw += ESCAPES.get(code, code).encode()
        at = m.end()
    raw += name[at:].encode()
    return raw.decode(errors="replace")


def classify(run: dict, run_dir: Path) -> dict:
    """Clasifica los cambios sin commitear de un run y dice qué avisos merecen.

    :param run: el contenido de su run.json.
    :param run_dir: su directorio, donde está `git.diff` si el árbol tenía cambios.
    :returns: `simulator_changes`, los archivos del simulador cambiados (None si no se sabe: un
        run sin estado de git, o con cambios y sin diff); `simulator_untracked`, los del
        simulador sin seguimiento, y `warnings`, cada uno {"code", "text"} como los del run y,
        el que dice que el run no se puede repetir, con `severe`. Si no se sabe qué cambios
        había, también avisa: no se puede decir si el simulador era el de ahora.
    """
    git = run.get("git") or {}
    dirty = git.get("dirty")
    diff = run_dir / "git.diff"
    if dirty is None or (dirty and not diff.is_file()):
        changed = None
    elif dirty:
        changed = [p for p in diff_files(diff.read_text()) if is_simulator(p)]
    else:
        changed = []
    # Los runs anteriores a `ls-files -z` guardaron entre comillas los nombres con tildes.
    names = [unquote(n[1:-1]) if n[:1] == n[-1:] == '"' else n for n in git.get("untracked") or []]
    untracked = [p for p in names if is_simulator(p)]
    warnings = []
    if changed is None:
        text = "code unknown: can't tell which code made this run"
        warnings.append({"code": "code_unknown", "text": text})
    if changed:
        text = f"uncommitted simulator changes: {named(changed)}"
        warnings.append({"code": "uncommitted_simulator_changes", "text": text})
    if untracked:
        text = f"untracked simulator files, not reproducible: {named(untracked)}"
        warnings.append({"code": "untracked_simulator_files", "text": text, "severe": True})
    return {"simulator_changes": changed, "simulator_untracked": untracked, "warnings": warnings}


def named(paths: list[str]) -> str:
    """Nombra unos archivos para un aviso: los primeros, cortos, y cuántos más hay."""
    shown = ", ".join(p.removeprefix(SHOWN_FROM) for p in paths[:SHOWN_FILES])
    more = len(paths) - SHOWN_FILES
    return f"{shown} and {more} more" if more > 0 else shown
