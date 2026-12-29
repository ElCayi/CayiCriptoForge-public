"""Qué cambios sin commitear de un run avisan: solo los del simulador (panel/provenance.py)."""

import ast
import importlib
import inspect
import subprocess
import sys
from pathlib import Path

import pytest

from cayiforge.backtest import metric_help
from cayiforge.backtest.simulator import SIMULATOR, is_simulator
from cayiforge.panel.provenance import classify, diff_files, unquote

# Los módulos de data/ que no son del simulador: traen y escriben datos, no los leen para un run.
DATA_OUTSIDE = [
    "ingest", "binance", "hyperliquid", "catalog", "recorded", "ledger", "quarantine", "crosscheck",
    "delta", "extras", "servers", "overlap",
    "chd", "reconstruct", "witness", "binance_state",
    "corrections", "republished", "discrepancies", "zip_versions", "report", "resolve",
]  # fmt: skip
# Los módulos del simulador que un backtest no carga, a propósito, con su porqué. Ninguno desde
# Cli-1: la CLI (backtest/__main__.py), que lo lanza, quedó fuera del hash.
INSIDE_UNLOADED: set[str] = set()


def diff_of(*paths: str) -> str:
    """Un git.diff que toca `paths`, como lo escribe `git diff HEAD`."""
    return "".join(
        f"diff --git a/{p} b/{p}\nindex 1..2 100644\n--- a/{p}\n+++ b/{p}\n@@ -1 +1 @@\n-a\n+b\n"
        for p in paths
    )


def run_with(tmp_path: Path, diff: str | None, untracked: list[str] | None = None) -> dict:
    """El run.json de un run lanzado con `diff` sin commitear (None: árbol limpio)."""
    if diff is not None:
        (tmp_path / "git.diff").write_text(diff)
    git = {"commit": "a" * 40, "dirty": diff is not None or bool(untracked)}
    return {"git": git | {"untracked": untracked or []}}


def test_the_simulator_is_the_package_but_what_only_shows_or_downloads_and_the_lock() -> None:
    assert is_simulator("src/cayiforge/backtest/venue.py")
    assert is_simulator("src/cayiforge/backtest/store.py")  # decide qué se guarda
    assert is_simulator("src/cayiforge/strategies/grid_neutral.py")
    assert is_simulator("src/cayiforge/data/bars.py")
    assert is_simulator("src/cayiforge/__init__.py")
    assert is_simulator("src/cayiforge/data/__init__.py")
    assert not is_simulator("src/cayiforge/backtest/report.py")
    assert not is_simulator("src/cayiforge/backtest/metric_help.py")
    assert not is_simulator("src/cayiforge/backtest/trials.py")
    assert not is_simulator("src/cayiforge/backtest/judge.py")
    assert not is_simulator("src/cayiforge/backtest/freeze.py")
    assert not is_simulator("src/cayiforge/backtest/timestamp.py")  # sella la congelada
    assert not is_simulator("src/cayiforge/backtest/tsa_roots/digicert.pem")
    assert not is_simulator("src/cayiforge/backtest/simulator.py")  # solo dice qué cuenta
    assert not is_simulator("src/cayiforge/backtest/grid_pnl.py")  # se calcula al leer el run
    assert not is_simulator("src/cayiforge/backtest/hold_ref.py")  # también
    assert not is_simulator("src/cayiforge/backtest/gaps.py")  # cuenta huecos: no simula
    assert not is_simulator("src/cayiforge/backtest/band.py")  # relanza con el runner y apunta
    assert not is_simulator("src/cayiforge/backtest/verdict.py")  # juzga la incubación, puro
    assert not is_simulator("src/cayiforge/backtest/incubate.py")  # relanza, cuenta y apunta
    assert not is_simulator("src/cayiforge/backtest/paper.py")  # relanza el papel y lo guarda
    assert not is_simulator("src/cayiforge/backtest/chain.py")  # lee la cadena de la incubación
    assert not is_simulator("src/cayiforge/backtest/attempts.py")  # los intentos de una prueba
    # Las reglas de Hyperliquid con fecha: lo que eligen va, por su valor, en cada resultado.
    assert not is_simulator("src/cayiforge/backtest/hl_rules.toml")
    assert not is_simulator("src/cayiforge/backtest/hl_rules.py")
    assert not is_simulator("src/cayiforge/backtest/__main__.py")  # solo la línea de comandos
    assert is_simulator("src/cayiforge/backtest/selection.py")
    for name in DATA_OUTSIDE:
        assert not is_simulator(f"src/cayiforge/data/{name}.py")
    assert not is_simulator("src/cayiforge")  # el directorio no es un archivo de dentro
    assert not is_simulator("docs/backtest.md")


def test_a_new_module_warns_and_the_panel_does_not() -> None:
    assert is_simulator("src/cayiforge/risk/new_one.py")
    assert is_simulator("src/cayiforge/strategies/new_one.py")
    assert not is_simulator("src/cayiforge/panel/api.py")
    assert not is_simulator("src/cayiforge/panel/new_one.py")


def test_the_lock_warns_and_pyproject_does_not() -> None:
    assert is_simulator("uv.lock")
    assert not is_simulator("pyproject.toml")
    assert not is_simulator("flake.lock")
    assert not is_simulator("configs/backtest/grid_neutral_btcusdt.toml")


def test_a_backtest_loads_no_data_module_left_out_of_the_simulator() -> None:
    # Si el runner o una estrategia importaran uno, sus cambios moverían resultados sin avisar.
    code = (
        "import importlib, pkgutil, sys\n"
        "import cayiforge.backtest.runner, cayiforge.strategies as s\n"
        "for m in pkgutil.iter_modules(s.__path__):\n"
        "    importlib.import_module(f'{s.__name__}.{m.name}')\n"
        "print(' '.join(sys.modules))"
    )
    loaded = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            check=True).stdout.split()  # fmt: skip
    assert "cayiforge.data.bars" in loaded
    assert not {f"cayiforge.data.{name}" for name in DATA_OUTSIDE} & set(loaded)
    # El lector de las reglas de Hyperliquid sí lo carga (config.py), y está fuera del hash a
    # propósito: lo que elige va, valor a valor, en la config y en el resultado de cada run.
    assert "cayiforge.backtest.hl_rules" in loaded
    assert "cayiforge.backtest.grid_pnl" not in loaded  # fuera del hash: el backtest no lo usa
    assert "cayiforge.backtest.hold_ref" not in loaded
    assert "cayiforge.backtest.gaps" not in loaded
    assert "cayiforge.backtest.band" not in loaded
    assert "cayiforge.backtest.verdict" not in loaded
    assert "cayiforge.backtest.incubate" not in loaded
    assert "cayiforge.backtest.paper" not in loaded
    assert "cayiforge.backtest.chain" not in loaded
    assert "cayiforge.backtest.attempts" not in loaded


def test_every_module_in_the_simulator_hash_is_one_a_backtest_loads() -> None:
    # Un módulo nuevo entra en el hash (empieza avisando). Si el backtest no lo carga, cada commit
    # suyo dejaría todas las candidatas a freeze sin poder congelarse, sin mover ningún resultado:
    # o se saca por nombre en SIMULATOR, o va en INSIDE_UNLOADED con su porqué.
    code = (
        "import importlib, pkgutil, sys\n"
        "import cayiforge.backtest.runner, cayiforge.backtest.sweep, cayiforge.strategies as s\n"
        "for m in pkgutil.iter_modules(s.__path__):\n"
        "    importlib.import_module(f'{s.__name__}.{m.name}')\n"
        "print(' '.join(sys.modules))"
    )
    loaded = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            check=True).stdout.split()  # fmt: skip
    root = Path(__file__).resolve().parents[1]
    hashed = {
        ".".join(p.relative_to(root / "src").with_suffix("").parts).removesuffix(".__init__")
        for p in (root / "src" / "cayiforge").rglob("*.py")
        if "__pycache__" not in p.parts and is_simulator(p.relative_to(root).as_posix())
    }
    assert "cayiforge.backtest.runner" in hashed
    assert hashed - set(loaded) == INSIDE_UNLOADED


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "src" / "cayiforge" / "backtest" / "__main__.py"
CLI_PACKAGE = "cayiforge.backtest"
# Lo único del hash que usa la CLI: lanzar un run o un barrido, y leer o reindexar los runs.
CLI_USES_OF_THE_HASH = {
    ("sweep", "run_one"), ("sweep", "run"),
    ("store", "runs_location"), ("store", "load_index"), ("store", "rebuild_index"),
}  # fmt: skip
DYNAMIC = {"importlib", "__import__", "globals", "vars", "eval", "exec"}


def in_hash(module: str) -> bool:
    """Dice si el módulo `module` (con puntos) es un archivo del hash del simulador."""
    rel = Path("src", *module.split("."))
    return any(
        (ROOT / f).exists() and is_simulator(f.as_posix())
        for f in [rel.with_suffix(".py"), rel / "__init__.py"]
    )


def cli_problems(source: str) -> list[str]:
    """Lo que, en el código `source` de la CLI, podría mover un resultado sin mover el hash.

    Cuatro reglas (revisor de Cli-1, M-1):
    1. De cayiforge, solo `from cayiforge.backtest import <módulo>`: sin alias, sin relativos, sin
       `import cayiforge.x` ni `from cayiforge.backtest.x import y`.
    2. Cada uno de esos módulos sale solo como `módulo.atributo` en lectura, nunca suelto ni
       asignado.
    3. El atributo está definido en ese módulo, y no es otro módulo: `trials.metrics` o
       `freeze.store` llegarían al hash por la puerta de atrás.
    4. Del hash, solo CLI_USES_OF_THE_HASH; nada dinámico (importlib, `__import__`, `sys.modules`,
       eval, exec), y `pd.set_option` solo de `display.*`.
    Lo que es estado global del proceso (el contexto de `decimal`, p. ej.) no lo ve un AST: lo
    cubre el run de referencia del grid lanzado por la CLI (test_reference_runs.py).
    """
    tree, found = ast.parse(source), []
    modules: dict[str, str] = {}  # nombre local -> módulo de cayiforge
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [f"import {a.name}" for a in node.names if a.name.split(".")[0] == "cayiforge"]
        elif isinstance(node, ast.ImportFrom) and node.level:
            found.append(f"relative import from {'.' * node.level}{node.module or ''}")
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "cayiforge":
            if node.module != CLI_PACKAGE:
                found.append(f"from {node.module} import ...: only whole modules of {CLI_PACKAGE}")
            for a in node.names:
                if a.asname:
                    found.append(f"{a.name} as {a.asname}")
                modules[a.asname or a.name] = f"{node.module}.{a.name}"
    hashed = {name for name, module in modules.items() if in_hash(module)}
    if hashed != {"store", "sweep"}:
        found.append(f"imports from the hash: {sorted(hashed)}")
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    used: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in DYNAMIC:
            found.append(f"dynamic: {node.id}")
        if isinstance(node, ast.Attribute) and node.attr == "modules":
            found.append("sys.modules")
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "set_option":
            key = node.args[0] if node.args else None
            if not (isinstance(key, ast.Constant) and str(key.value).startswith("display.")):
                found.append("pd.set_option of something that is not display.*")
        if not (isinstance(node, ast.Name) and node.id in modules):
            continue
        up = parent[node]
        if not (isinstance(up, ast.Attribute) and isinstance(up.ctx, ast.Load)):
            found.append(f"{node.id} used bare, or assigned through")
            continue
        module = modules[node.id]
        try:
            target = getattr(importlib.import_module(module), up.attr)
        except (ImportError, AttributeError):
            found.append(f"{node.id}.{up.attr} does not exist")
            continue
        if inspect.ismodule(target) or getattr(target, "__module__", module) != module:
            found.append(f"{node.id}.{up.attr} is not defined in {module}")
        if node.id in hashed:
            used.add((node.id, up.attr))
    if used != CLI_USES_OF_THE_HASH:
        found.append(f"uses of the hash: {sorted(used ^ CLI_USES_OF_THE_HASH)}")
    return found


def test_the_backtest_cli_only_reaches_the_result_through_sweep() -> None:
    # __main__.py está fuera del hash: si llamara a config, runner, venue o metrics, o guardara un
    # run, un cambio suyo movería resultados sin mover el hash.
    assert not is_simulator(CLI.relative_to(ROOT).as_posix())
    assert cli_problems(CLI.read_text()) == []


@pytest.mark.parametrize(
    "added",
    [
        "from cayiforge.backtest import config",
        "store.save",
        "sweep.execute",
        "import cayiforge.backtest.runner",
        "sweep.metrics.DAYS_PER_YEAR = 252",
        "from cayiforge.backtest import runner as engine",
        "from cayiforge.backtest.config import load",
        "from cayiforge.backtest.sweep import execute",
        "from cayiforge.backtest.sweep import metrics",
        "from . import metrics",
        "from .config import load",
        "from cayiforge.strategies.hold import Hold",
        'getattr(sweep, "metrics").DAYS_PER_YEAR = 252',
        "engine = sweep",
        "sweep.run_one = print",
        "trials.metrics.DAYS_PER_YEAR = 252",
        "freeze.store.save = print",
        'importlib.import_module("cayiforge.backtest.metrics")',
        '__import__("cayiforge.backtest.metrics")',
        'sys.modules["cayiforge.backtest.metrics"]',
        'eval("1")',
        'pd.set_option("future.infer_string", False)',
    ],
)
def test_the_cli_guard_catches_what_would_reach_the_result(added: str) -> None:
    # Las mutaciones del revisor de Cli-1 (M-1), añadidas al final del __main__.py de hoy: con el
    # test de antes, ocho pasaban moviendo un resultado y sin mover el hash.
    assert cli_problems(f"{CLI.read_text()}\n{added}\n") != []


def test_every_simulator_rule_names_something_that_exists() -> None:
    root = Path(__file__).resolve().parents[1]
    assert all((root / rule.removeprefix("!")).exists() for rule in SIMULATOR)


def test_a_clean_run_has_no_warnings(tmp_path: Path) -> None:
    result = classify(run_with(tmp_path, None), tmp_path)
    assert result == {"simulator_changes": [], "simulator_untracked": [], "warnings": []}


def test_changes_outside_the_simulator_do_not_warn(tmp_path: Path) -> None:
    diff = diff_of("docs/backtest.md", "tests/test_grid.py", "web/src/main.ts")
    result = classify(run_with(tmp_path, diff, ["notes.txt"]), tmp_path)
    assert result["warnings"] == []
    assert result["simulator_changes"] == []


def test_simulator_changes_warn_and_name_their_files(tmp_path: Path) -> None:
    diff = diff_of("docs/backtest.md", "src/cayiforge/backtest/runner.py",
                   "src/cayiforge/backtest/venue.py")  # fmt: skip
    result = classify(run_with(tmp_path, diff), tmp_path)
    assert result["simulator_changes"] == [
        "src/cayiforge/backtest/runner.py",
        "src/cayiforge/backtest/venue.py",
    ]
    (warning,) = result["warnings"]
    assert warning == {
        "code": "uncommitted_simulator_changes",
        "text": "uncommitted simulator changes: backtest/runner.py, backtest/venue.py",
    }


def test_untracked_simulator_files_warn_harder(tmp_path: Path) -> None:
    untracked = ["src/cayiforge/strategies/grid_neutral.py", "tests/test_grid.py"]
    result = classify(run_with(tmp_path, "\n", untracked), tmp_path)
    assert result["simulator_untracked"] == ["src/cayiforge/strategies/grid_neutral.py"]
    assert result["warnings"] == [
        {
            "code": "untracked_simulator_files",
            "text": "untracked simulator files, not reproducible: strategies/grid_neutral.py",
            "severe": True,
        }
    ]


def test_a_long_list_of_files_is_cut(tmp_path: Path) -> None:
    untracked = [f"src/cayiforge/strategies/s{i}.py" for i in range(6)]
    (warning,) = classify(run_with(tmp_path, "\n", untracked), tmp_path)["warnings"]
    assert warning["text"].endswith("strategies/s3.py and 2 more")


UNKNOWN = {"code": "code_unknown", "text": "code unknown: can't tell which code made this run"}


def test_a_run_without_git_state_is_unknown_and_warns(tmp_path: Path) -> None:
    for run in [{}, {"git": {"commit": None, "dirty": None, "untracked": []}}]:
        result = classify(run, tmp_path)
        assert result == {
            "simulator_changes": None,
            "simulator_untracked": [],
            "warnings": [UNKNOWN],
        }


def test_a_dirty_run_without_its_diff_is_unknown_and_warns(tmp_path: Path) -> None:
    run = {"git": {"commit": "a" * 40, "dirty": True, "untracked": []}}
    result = classify(run, tmp_path)
    assert result["simulator_changes"] is None
    assert result["warnings"] == [UNKNOWN]


# Un diff de git de verdad: un archivo movido a un nombre con " b/" y tilde (git pone comillas a
# uno de los dos nombres de la cabecera), uno con tilde y uno con " b/" en el nombre.
REAL_DIFF = r"""diff --git a/old name.py "b/nuevo b/\303\261.py"
similarity index 80%
rename from old name.py
rename to "nuevo b/\303\261.py"
index 9405325..2c7a5e1 100644
diff --git "a/se\303\261al.py" "b/se\303\261al.py"
index 587be6b..3b20426 100644
--- "a/se\303\261al.py"
+++ "b/se\303\261al.py"
@@ -1 +1,2 @@
 x
+z
diff --git a/x b/y.py b/x b/y.py
index 975fbec..c62bb26 100644
--- a/x b/y.py	
+++ b/x b/y.py	
@@ -1 +1,2 @@
 y
+w
"""


def test_names_in_a_real_diff_come_out_as_they_are() -> None:
    assert diff_files(REAL_DIFF) == ["old name.py", "nuevo b/ñ.py", "señal.py", "x b/y.py"]


def test_a_renamed_file_counts_by_both_names() -> None:
    old, new = "src/cayiforge/strategies/old.py", "docs/old.py"
    diff = (
        f"diff --git a/{old} b/{new}\nsimilarity index 100%\nrename from {old}\nrename to {new}\n"
    )
    assert diff_files(diff) == [old, new]


def test_a_name_with_b_slash_is_not_split() -> None:
    path = "src/cayiforge/strategies/a b/c.py"
    assert diff_files(diff_of(path)) == [path]


def test_a_name_with_an_accent_counts(tmp_path: Path) -> None:
    name = r"src/cayiforge/strategies/se\303\261al.py"
    result = classify(run_with(tmp_path, f'diff --git "a/{name}" "b/{name}"\n'), tmp_path)
    assert result["simulator_changes"] == ["src/cayiforge/strategies/señal.py"]


def test_unquote_undoes_what_git_escapes() -> None:
    assert unquote(r"tab\there \"q\" back\\slash \303\261") == 'tab\there "q" back\\slash ñ'


def test_quoted_untracked_names_of_old_runs_count(tmp_path: Path) -> None:
    run = run_with(tmp_path, "\n", ['"src/cayiforge/strategies/se\\303\\261al.py"'])
    result = classify(run, tmp_path)
    assert result["simulator_untracked"] == ["src/cayiforge/strategies/señal.py"]


def test_every_provenance_warning_is_explained(tmp_path: Path) -> None:
    run = run_with(tmp_path, diff_of("src/cayiforge/backtest/venue.py"),
                   ["src/cayiforge/strategies/x.py"])  # fmt: skip
    warnings = classify({}, tmp_path)["warnings"] + classify(run, tmp_path)["warnings"]
    assert [w["code"] for w in warnings] == list(metric_help.PROVENANCE_WARNINGS)
