"""El registro de pruebas: escritura concurrente, cadena de hashes e identidad de una prueba."""

import ast
import dataclasses
import hashlib
import importlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from decimal import Decimal
from pathlib import Path

import msgspec
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from nautilus_trader.model.data import FundingRateUpdate
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.persistence.catalog import ParquetDataCatalog

import trials_demo
from cayiforge import strategies
from cayiforge.backtest import __main__ as cli
from cayiforge.backtest import config, hl_rules, judge, runner, store, sweep, trials
from cayiforge.data.bars import INTERVALS, candles_to_bars
from test_backtest import HL, INST, T0, exact, make_catalog, run_config

BASE = {
    "name": "a",
    "family": "f",
    "data": {"instrument": "X", "bar": "4h", "start": "2024-01-01", "end": "2025-01-01"},
    "strategy": {"path": "m:C", "params": {"fast": 10, "slow": 30}},
}


def key(d: dict, strategy_hash: str = "s") -> str:
    """Calcula la `trial_key` de la config `d`."""
    return trials.trial_key(config.from_dict(d), strategy_hash)


def test_concurrent_appends_keep_every_line_and_the_chain(tmp_path: Path) -> None:
    code = (
        "import sys; from cayiforge.backtest import trials\n"
        "for i in range(200): trials.append({'event': 'x', 'p': int(sys.argv[1]), 'i': i})"
    )
    env = {**os.environ, trials.ENV: str(tmp_path)}
    procs = [subprocess.Popen([sys.executable, "-c", code, str(p)], env=env) for p in range(8)]
    assert [p.wait() for p in procs] == [0] * 8
    registry = trials.read(tmp_path)
    assert registry.problems == []
    assert len(registry.events) == 1600
    assert {(e["p"], e["i"]) for e in registry.events} == {
        (p, i) for p in range(8) for i in range(200)
    }


def test_an_edited_or_deleted_line_breaks_the_chain(tmp_path: Path) -> None:
    for i in range(4):
        trials.append({"event": "x", "i": i}, tmp_path)
    log = tmp_path / trials.LOG
    lines = log.read_text().splitlines()
    assert trials.read(tmp_path).problems == []
    log.write_text("\n".join([lines[0], lines[1].replace('"i": 1', '"i": 7'), *lines[2:]]) + "\n")
    assert trials.read(tmp_path).problems == ["line 3 does not follow the previous one"]
    log.write_text("\n".join([lines[0], *lines[2:]]) + "\n")
    assert trials.read(tmp_path).problems == ["line 2 does not follow the previous one"]


def test_a_line_that_is_not_an_event_is_a_problem_and_not_a_crash(tmp_path: Path) -> None:
    # m-6 del revisor-b del paso del registro: una línea de JSON válido que no es un objeto
    # sacaba a `read` con una traza (AttributeError), y unos bytes que no son texto, también.
    trials.append({"event": "x"}, tmp_path)
    log = tmp_path / trials.LOG
    log.write_bytes(log.read_bytes() + b'"text"\n[1]\n3\nnull\nnot json\n\xff\xfe\n')
    registry = trials.read(tmp_path)
    assert registry.problems == [
        "line 2 is not an event",
        "line 3 is not an event",
        "line 4 is not an event",
        "line 5 is not an event",
        "line 6 is not JSON",
        "line 7 is not JSON",
    ]
    assert len(registry.events) == 1 and len(registry.hashes) == 7


def test_the_last_line_is_found_past_a_chunk(tmp_path: Path) -> None:
    big = trials.append({"event": "x", "pad": "y" * 10_000}, tmp_path)
    after = trials.append({"event": "x"}, tmp_path)
    assert after["prev"] == trials.hashlib.sha256(json.dumps(big).encode()).hexdigest()
    assert trials.read(tmp_path).problems == []


def test_the_trial_key_ignores_what_does_not_decide() -> None:
    k = key(BASE)
    assert key({**BASE, "strategy": {"path": "m:C", "params": {"fast": 10.0, "slow": 30}}}) == k
    assert key({**BASE, "name": "b", "family": "g"}) == k
    assert key({**BASE, "data": {**BASE["data"], "catalog": "elsewhere"}}) == k
    assert key({**BASE, "data": {**BASE["data"], "execution_bar": "1h"}}) == k
    assert key({**BASE, "rules": {"taker_fee": 0.001}}) == k
    assert key({**BASE, "venue": {"taker_fee": 0.001}}) == k  # donde vivían antes de la tabla
    assert key({**BASE, "strategy": {"path": "m:C", "params": {"slow": 30, "fast": 10}}}) == k
    # Y cambia con lo que decide.
    assert key({**BASE, "strategy": {"path": "m:C", "params": {"fast": 11, "slow": 30}}}) != k
    assert key({**BASE, "data": {**BASE["data"], "bar": "15m"}}) != k
    assert key({**BASE, "data": {**BASE["data"], "end": "2025-02-01"}}) != k
    assert key({**BASE, "account": {"leverage": 2}}) != k
    assert key(BASE, strategy_hash="t") != k


def test_the_rules_of_a_saved_config_are_compared_with_those_of_today() -> None:
    today = hl_rules.current()
    now = config.from_dict(BASE).to_dict()
    assert trials.config_rules(now) == hl_rules.values(today)
    assert trials.rule_changes(now) == [] and trials.assumption_changes(now) == []
    # Las reglas no son un supuesto del modelo: se miran aparte.
    free = now | {"rules": now["rules"] | {"taker_fee": 0.0}}
    assert trials.assumption_changes(free) == []
    assert trials.rule_changes(free) == ["rules.taker_fee = 0.0 (today 0.00045)"]
    assert trials.rule_changes(now, today | {"taker_fee": 0.0005}) == [
        "rules.taker_fee = 0.00045 (today 0.0005)"
    ]
    # Un lanzamiento de antes de la tabla con fecha las trae dentro de `venue`.
    old = {k: v for k, v in now.items() if k != "rules"} | {"venue": now["venue"] | now["rules"]}
    assert trials.config_rules(old) == hl_rules.values(today)
    assert trials.rule_changes(old) == [] and trials.assumption_changes(old) == []
    del old["venue"]["maker_fee"]
    assert trials.rule_changes(old) == ["rules.maker_fee = None (today 0.00015)"]
    # Las de un resultado: la fila que apuntó o, en uno de antes de la tabla, las de su lanzamiento.
    row = today | {"taker_fee": 0.0005}
    assert trials.rules_of({"rules": row}, {"config": now}) == hl_rules.values(row)
    assert trials.rules_of({}, {"config": now}) == hl_rules.values(today)
    assert trials.rules_of({}, {}) == {}
    assert trials.told_rules({}, today)[0] == "rules.taker_fee = None (today 0.00045)"


def test_a_rules_table_that_cannot_be_read_launches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de la tanda B, m-1 (su sonda P2): una config guardada trae sus cinco valores y se
    # construye sin leer la tabla; al lanzarla, la tabla rota saltaba después de apuntar el
    # lanzamiento, que quedaba sin resultado ni error y contaba como prueba en curso.
    cfg = run_config(make_catalog(tmp_path, [10_000.0, 10_100.0, 10_200.0]), 1, 1)
    read = hl_rules.rows

    def broken(path: Path | None = None) -> list[dict]:
        raise ValueError("row 2: it lacks maker_fee")

    monkeypatch.setattr(hl_rules, "rows", broken)
    again = config.from_dict(cfg.to_dict())
    assert again == cfg
    with pytest.raises(ValueError, match="row 2: it lacks maker_fee"):
        runner.run(again)
    assert trials.read().events == []
    pending, planned = judge.in_progress(trials.read())
    assert pending == {} and not planned
    # Con la tabla arreglada, esa misma config corre y se apunta.
    monkeypatch.setattr(hl_rules, "rows", read)
    runner.run(again)
    assert [e["event"] for e in trials.read().events] == ["launch", "result"]


def test_the_requested_hash_leaves_out_the_rules() -> None:
    now = config.from_dict(BASE).to_dict()
    assert trials.requested_sha256(now) == trials.requested_sha256(now | {"rules": {}})
    assert trials.requested_sha256(now) != trials.requested_sha256(now | {"name": "b"})
    assert trials.requested_sha256(now) != trials.digest(now)


def test_a_result_records_the_row_of_the_rules_it_was_simulated_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = make_catalog(tmp_path, [10_000.0, 10_100.0, 10_200.0])
    today = hl_rules.current()

    def results() -> list[dict]:
        return [e for e in trials.read().events if e["event"] == "result"]

    cfg = run_config(catalog, 1, 1)
    r = runner.run(cfg)
    assert results()[-1]["rules"] == today  # la fila entera: since, source, measured y valores
    # A mano: los valores, sin fecha ni fuente. Mueven el resultado sin mover la prueba.
    f = runner.run(dataclasses.replace(cfg, rules=dataclasses.replace(cfg.rules, taker_fee=0.0)))
    one, two = results()
    custom = {"since": None, "source": None, "measured": None}
    assert two["rules"] == custom | hl_rules.values(today) | {"taker_fee": 0.0}
    assert two["trial_key"] == one["trial_key"] and two["codeless_key"] == one["codeless_key"]
    assert two["assumptions_sha256"] == one["assumptions_sha256"]
    assert f.equity.equity.iloc[-1] > r.equity.equity.iloc[-1]
    # Con una fila nueva en la tabla, el run siguiente la toma y la apunta, y es la misma
    # config pedida: el hash de lo pedido no lleva las reglas.
    new = today | {"since": "2026-12-01", "taker_fee": 0.0005}
    monkeypatch.setattr(hl_rules, "rows", lambda path=None: [today, new])
    runner.run(run_config(catalog, 1, 1))
    assert results()[-1]["rules"] == new and results()[-1]["trial_key"] == one["trial_key"]
    launches = [e for e in trials.read().events if e["event"] == "launch"]
    assert len({e["requested_sha256"] for e in launches}) == 1
    assert [e["config"]["rules"]["taker_fee"] for e in launches] == [0.00045, 0.0, 0.0005]


def test_a_launch_from_before_the_market_buffer_counts_as_other_assumptions() -> None:
    # R-3: el colchón de envío es un supuesto del simulador. El lanzamiento de
    # una prueba anterior a la ronda 19 no lo trae, así que cuenta como simulada con otros
    # supuestos, y `family_assumptions` no deja congelar en su familia mientras cuente.
    launch = dataclasses.replace(config.from_dict(BASE), venue=config.Venue()).to_dict()
    assert trials.assumption_changes(launch) == []
    del launch["venue"]["market_buffer_bps"]
    assert trials.assumption_changes(launch) == ["venue.market_buffer_bps = None (default 50.0)"]


def test_the_stops_move_neither_the_assumptions_nor_the_keys_of_todays_configs() -> None:
    # Cambiar el simulador mueve su hash, no estas dos cosas: con un supuesto nuevo, ninguna
    # familia de hoy se podría congelar, y con otra clave, repetir una prueba sumaría en M en vez
    # de sustituirla. Por eso las cifras de los stops son constantes del código y no campos de
    # `Venue`. Las claves son las de cada config sin resolver, con un hash de estrategia fijo.
    assert trials.DEFAULT_ASSUMPTIONS == {
        "venue.slippage_bps": 1.5,
        "venue.market_buffer_bps": 50.0,
        "venue.funding_instrument": "BTC-USD-PERP.HYPERLIQUID",
        "venue.funding_proxy_instrument": "BTCUSDT-PERP.BINANCE",
        "venue.funding_proxy_factor": 1.93,
        "venue.funding_proxy_intercept": 0.0,
        "data.execution_bar": "1m",
        "data.max_unwatched_share": 0.01,
    }
    configs = Path(__file__).resolve().parents[1] / "configs"
    keys = {
        "backtest/grid_neutral_btcusdt": "130c97a4e9fc113e",
        "backtest/sma_cross_btcusdt_1h": "9ffd71b4da9f0f1f",
        "backtest/sma_cross_hyperliquid_1h": "4adff785c8307003",
        "demo/panel_demo_backstop": "b24d5239aa4dd8b3",
        "demo/panel_demo_market": "eae4de34e00f775b",
        "demo/panel_demo_stop": "a0066a2bf0499730",
    }
    for name, expected in keys.items():
        cfg = config.load(configs / f"{name}.toml")
        assert trials.trial_key(cfg, "0" * 64).startswith(expected), name


def test_the_strategy_hash_follows_logic_not_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(tmp_path))
    source = '"""Doc."""\n\n\ndef signal(x: float) -> bool:\n    """Doc."""\n    return x > 1\n'
    variants = {
        "base": source,
        "commented": source.replace("return x > 1", "return x > 1  # por qué"),
        "redocumented": source.replace('"""Doc."""', '"""Otra explicación."""'),
        "reformatted": source.replace("x > 1", "(x > 1)"),
        "logic": source.replace("x > 1", "x >= 1"),
    }
    hashes = {}
    for name, text in variants.items():
        (tmp_path / f"strat_{name}.py").write_text(text)
        hashes[name] = trials.strategy_sha256(f"strat_{name}:S")
    assert hashes["commented"] == hashes["redocumented"] == hashes["reformatted"] == hashes["base"]
    assert hashes["logic"] != hashes["base"]
    with pytest.raises(ModuleNotFoundError):
        trials.strategy_sha256("strat_none:S")


# Toca lo que más varía al regenerar el código: decoradores, anotaciones, f-strings, lambdas,
# solo-posicionales, async. Su hash es el mismo en Python 3.12, 3.13 y 3.14.
SNIPPET = '''"""Módulo."""

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    """Config."""

    levels: int = 20
    width: float = 0.5  # comentario
    tags: tuple[str, ...] = ()


def signal(x: float, *, k: int = 2, **kw: object) -> str | None:
    """Doc."""
    if x > 1 and not kw:
        return f"{x:.2f} {k!r} {math.pi}"
    return None if x < 0 else (lambda y: y * 2)(x) and None


async def tick(seq: list[int], /) -> int:
    return sum(i ** 2 for i in seq if i % 2) + seq[-1:][0]
'''


def test_the_defaults_of_every_strategy_are_read_as_its_config_class_has_them() -> None:
    # La clave sin el código lleva los valores por defecto de la clase de config, y
    # en las pruebas viejas se leen del árbol sintáctico del código de entonces, sin importarlo
    # (Dk = c). Con el código de hoy, lo leído tiene que ser lo que da la clase importada.
    package = Path(strategies.__file__).parent
    checked = []
    for module in sorted(package.glob("*.py")):
        source = module.read_text()
        tree = ast.parse(source)
        for node in tree.body:
            if not isinstance(node, ast.ClassDef) or not node.name.endswith("Config"):
                continue
            path = f"cayiforge.strategies.{module.stem}:{node.name.removesuffix('Config')}"
            # Como el runner: el hash antes de importar, o un run posterior en este proceso no
            # sabría qué código cargó (`trials.loaded_strategy_sha256`).
            trials.loaded_strategy_sha256(path)
            cls = getattr(importlib.import_module(path.split(":")[0]), node.name)
            own = inspect.get_annotations(cls)
            imported = {
                f.name: f.default
                for f in msgspec.structs.fields(cls)
                if f.name in own and f.default is not msgspec.NODEFAULT
            }
            assert trials.config_defaults(source, path) == imported, path
            checked.append(path)
    assert len(checked) == 3  # hold, grid_neutral y sma_cross
    grid = "cayiforge.strategies.grid_neutral:GridNeutral"
    assert trials.config_defaults((package / "grid_neutral.py").read_text(), grid) == {
        "lower": None, "upper": None, "range_days": 30, "levels": 20, "budget": None,
        "leverage": None, "stop_k": 1.0,
    }  # fmt: skip


CONFIG = "class SConfig(StrategyConfig):\n"  # lo que precede a los campos de una config de prueba
NOT_A_LITERAL = "SConfig.a (N) is not a literal, nor a constant of its module assigned once"


@pytest.mark.parametrize(
    ("code", "read"),
    [
        (
            "N = 3\n" + CONFIG + "    a: int = N\n    b: tuple = (1, 2)\n    c: float = -1.5\n"
            "    d: str\n    e: ClassVar[int] = 7\n    f = 9\n",
            {"a": 3, "b": [1, 2], "c": -1.5},
        ),
        ("class SConfig(nautilus_trader.config.StrategyConfig):\n    a: int = 1\n", {"a": 1}),
        ("class Other:\n    pass\n", "SConfig is not defined once at the top of its module"),
        ("class SConfig(BaseConfig):\n    a: int = 1\n", "inherits from BaseConfig, not only"),
        (CONFIG + "    a: Decimal = Decimal('1')\n", "SConfig.a (Decimal('1')) is not a literal"),
        ("N = 1\nN = 2\n" + CONFIG + "    a: int = N\n", NOT_A_LITERAL),
        ("from x import N\n" + CONFIG + "    a: int = N\n", NOT_A_LITERAL),
        ("N = 1\ndef f():\n    global N\n    N = 2\n" + CONFIG + "    a: int = N\n", NOT_A_LITERAL),
        ("N, M = 1, 2\n" + CONFIG + "    a: int = N\n", NOT_A_LITERAL),
        (CONFIG + "    a: set = {1}\n", "SConfig.a ({1}) is not a literal"),
    ],
)
def test_the_defaults_are_literals_or_refused(code: str, read: dict | str) -> None:
    # Sin ejecutar el módulo: un valor que no es un literal, o una constante que podría valer otra
    # cosa al crear la clase, no se adivina; se niega diciendo cuál.
    if isinstance(read, dict):
        assert trials.config_defaults(code, "m:S") == read
        return
    with pytest.raises(ValueError, match=re.escape(read)):
        trials.config_defaults(code, "m:S")


def git_commit(repo: Path, message: str) -> None:
    """Commitea lo añadido en `repo`, con un autor de prueba."""
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", message], check=True)  # fmt: skip


TOY = "cayiforge.strategies.toy:Toy"
TOY_CODE = (
    "from nautilus_trader.config import StrategyConfig\n\nK = 2\n\n\n"
    "class ToyConfig(StrategyConfig, frozen=True):\n    a: int = K\n    b: float = {b}\n"
)


def old_result(tmp_path: Path, **run: object) -> tuple[dict, dict, Path, Path, dict, list[str]]:
    """Un resultado apuntado antes de la clave sin el código, con su run guardado y su repo.

    El repo tiene dos versiones de la estrategia `TOY`: la del run (b = 1.0) y otra después
    (b = 3.0), la de hoy. `run` cambia lo que guarda run.json en `git`.

    :returns: el resultado, su lanzamiento, el directorio de los runs, el repo, los campos de la
        prueba (`trial_fields`) y los dos commits.
    """
    repo = tmp_path / "repo"
    module = repo / "src" / "cayiforge" / "strategies" / "toy.py"
    module.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    commits = []
    for b in ("1.0", "3.0"):
        module.write_text(TOY_CODE.format(b=b))
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        git_commit(repo, b)
        commits.append(store.git("rev-parse", "HEAD", repo=repo))
    cfg = run_config(str(tmp_path / "catalog"), 3, 1)
    cfg = dataclasses.replace(cfg, strategy=config.Strategy(TOY, {"a": 5}))
    code = trials.source_sha256(TOY_CODE.format(b="1.0"))
    fields = trials.trial_fields(cfg)
    runs = tmp_path / "runs"
    (runs / "r1").mkdir(parents=True)
    (runs / "r1" / "config.json").write_text(json.dumps(cfg.to_dict()))
    state = {"commit": commits[0], "dirty": False, "untracked": []} | run
    (runs / "r1" / "run.json").write_text(json.dumps({"run_id": "r1", "git": state}))
    result = {"event": "result", "run_id": "r1", "status": "ok",
              "trial_key": trials.trial_key(cfg, code)}  # fmt: skip
    return result, {"strategy_sha256": code}, runs, repo, fields, commits


def test_the_key_of_an_old_result_is_derived_with_the_defaults_of_then(tmp_path: Path) -> None:
    # Cayi, Dk = c: los valores por defecto, del código de entonces (b = 1.0), nunca del de hoy
    # (b = 3.0); y la misma clave que apuntaría hoy un run con aquel código (Dk = a).
    result, launch, runs, repo, fields, _ = old_result(tmp_path)
    key = trials.derived_codeless_key(result, launch, runs, repo)
    then = {"a": 2, "b": 1.0}
    assert key == trials.codeless_digest(fields, then)
    assert key != trials.codeless_digest(fields, {"a": 2, "b": 3.0})
    saved = config.load(runs / "r1" / "config.json")
    assert key == trials.codeless_key(saved, then)


@pytest.mark.parametrize(
    "case",
    ["no run", "dirty", "dirty unknown", "no commit", "unknown commit", "another config",
     "another code", "no module", "not a literal"],
)  # fmt: skip
def test_the_key_of_an_old_result_is_not_derived_when_it_cannot_be_exact(
    tmp_path: Path, case: str
) -> None:
    result, launch, runs, repo, fields, commits = old_result(tmp_path)
    run_json = runs / "r1" / "run.json"
    state = json.loads(run_json.read_text())

    def saved_git(**changes: object) -> None:
        run_json.write_text(json.dumps(state | {"git": state["git"] | changes}))

    if case == "no run":
        shutil.rmtree(runs / "r1")
        why = f"its run is not in {runs}"
    elif case == "dirty":
        saved_git(dirty=True)
        why = f"it was run on {commits[0][:12]} with changes in the tree (dirty)"
    elif case == "dirty unknown":
        saved_git(dirty=None)
        why = "its run.json does not say whether the tree had changes"
    elif case == "no commit":
        saved_git(commit=None)
        why = "its run.json does not say its git commit"
    elif case == "unknown commit":
        saved_git(commit="0" * 40)
        why = "the commit 000000000000 of its run is not in"
    elif case == "another config":
        saved = json.loads((runs / "r1" / "config.json").read_text())
        saved["strategy"]["params"] = {"a": 6}
        (runs / "r1" / "config.json").write_text(json.dumps(saved))
        why = "do not give the trial_key in the registry"
    elif case == "another code":
        # El lanzamiento dice el código de hoy, y su trial_key casa con él: pero el commit del
        # run tiene el de entonces.
        code = trials.source_sha256(TOY_CODE.format(b="3.0"))
        launch = {"strategy_sha256": code}
        result = result | {"trial_key": trials.digest(fields | {"strategy_sha256": code})}
        why = "is not the code it ran (another sha256)"
    elif case == "no module":
        subprocess.run(["git", "-C", str(repo), "rm", "-q", "-r", "src"], check=True)
        git_commit(repo, "sin")
        saved_git(commit=store.git("rev-parse", "HEAD", repo=repo))
        why = "has no src/cayiforge/strategies/toy.py"
    else:
        code = TOY_CODE.format(b="1.0").replace("b: float = 1.0", "b: float = float('1')")
        module = repo / "src" / "cayiforge" / "strategies" / "toy.py"
        module.write_text(code)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        git_commit(repo, "call")
        saved_git(commit=store.git("rev-parse", "HEAD", repo=repo))
        launch = {"strategy_sha256": trials.source_sha256(code)}
        result = result | {"trial_key": trials.digest(
            fields | {"strategy_sha256": trials.source_sha256(code)})}  # fmt: skip
        why = "the default of ToyConfig.b (float('1')) is not a literal"
    with pytest.raises(ValueError, match=re.escape(why)):
        trials.derived_codeless_key(result, launch, runs, repo)


def test_the_code_hash_does_not_depend_on_the_python_version(tmp_path: Path) -> None:
    # Si una versión de Python lo cambia, todas las `trial_key` cambiarían con ella y repetir una
    # prueba la contaría dos veces: hay que decidir qué hacer antes de subir Python.
    (tmp_path / "snippet.py").write_text(SNIPPET)
    assert trials.code_sha256(tmp_path / "snippet.py") == (
        "ae1bcc0a7f7b01fb0fef4d11f6720d0cac9eced91bf1fb5e8177a059b56dd2bf"
    )


# Lo único que puede importar una estrategia: una lista blanca. Lo que no
# está aquí no entra, se llame como se llame: una lista negra de librerías que cargan modelos
# siempre deja fuera alguna (`xgboost.Booster(model_file=…)` no importaba nada prohibido ni
# llamaba a `load`). Ampliarla es editar este test, a la vista de la revisión.
STRATEGY_MAY_IMPORT = {
    "decimal",
    "pandas",
    # De cayiforge, solo lo que no es lógica de trading:
    "cayiforge.backtest.exchange_rules",  # precios y lotes de Hyperliquid (hl_price, floor_qty…)
    # La regla de margen de Hyperliquid, pura: a qué precio se comprueba una orden a mercado.
    "cayiforge.backtest.margin",
    "cayiforge.backtest.config",  # RunConfig, el tipo de la config que recibe resolve_params
    "cayiforge.data.bars",  # INTERVALS y bar_type, para leer barras del catálogo
}
STRATEGY_ENGINE = "nautilus_trader"  # el motor: él y cualquiera de sus módulos
# Y, aun con lo permitido, no abre archivos: pandas también lee.
# `open(...)`, los métodos que leen o cargan uno, también todo `read_*` (`pd.read_parquet`,
# `Path.read_text`…), y lo que correría código o importaría sin nombrarlo: `__import__`, `exec`,
# `eval`, `compile` y `__builtins__` (`__builtins__['open']`). Ni llamados ni nombrados: `f =
# pd.read_parquet` también cuenta. Caen con ellos `re.compile` o `json.load`, el lado seguro.
STRATEGY_MUST_NOT_CALL = {
    "open",
    "load",
    "load_model",
    "__import__",
    "exec",
    "eval",
    "compile",
    "__builtins__",
}
# Lo que dice el test cuando una estrategia se sale de la lista: qué hacer.
STRATEGY_LOCK = (
    "a strategy imports only what STRATEGY_MAY_IMPORT lists (and nautilus_trader), and opens no "
    "file. If a new strategy needs another library, add it to STRATEGY_MAY_IMPORT in this test, "
    "where the review sees it: never one that loads a model trained outside the run without "
    'asking Cayi (docs/backtest.md, "Un modelo cuenta como prueba"). Logic shared with another '
    "strategy stays in each file: one strategy, one file"
)


def strategy_breaches(package: Path) -> list[str]:
    """Lista lo que el código de `package` hace y una estrategia no puede, como "archivo: qué".

    Importar algo que no está en la lista blanca (STRATEGY_MAY_IMPORT y el motor), con un import
    relativo o trayendo por su nombre una función de STRATEGY_MUST_NOT_CALL o un `read_*`, o
    llamar a una o nombrarla. `from padre import hijo` cuenta como importar `padre.hijo` cuando
    la lista tiene algo dentro de `padre` (`from cayiforge.backtest import config` es
    `cayiforge.backtest.config`). Mira el código, no lo ejecuta: frena el despiste, no a quien
    quiera saltárselo (una librería permitida que leyera archivos por otro nombre, como
    `pd.HDFStore`, o un `getattr` con el nombre construido no los ve).
    """

    def opens_files(name: str) -> bool:
        return name in STRATEGY_MUST_NOT_CALL or name.startswith("read_")

    def imported(node: ast.AST) -> list[str]:
        if isinstance(node, ast.ImportFrom):
            if node.level:
                return ["(relative import)"]
            module = node.module or ""
            if any(allowed.startswith(f"{module}.") for allowed in STRATEGY_MAY_IMPORT):
                return [f"{module}.{alias.name}" for alias in node.names]
            return [module]
        if isinstance(node, ast.Import):
            return [alias.name for alias in node.names]
        return []

    def named(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        return node.attr if isinstance(node, ast.Attribute) else ""

    def breaches(node: ast.AST, called: set[ast.expr]) -> list[str]:
        found = [
            f"imports {name}"
            for name in imported(node)
            if name not in STRATEGY_MAY_IMPORT and name.split(".")[0] != STRATEGY_ENGINE
        ]
        if isinstance(node, ast.ImportFrom):
            # Traída con otro nombre (`from pandas import read_parquet as table`), la llamada de
            # abajo no la reconocería.
            found += [f"imports {a.name}()" for a in node.names if opens_files(a.name)]
        if isinstance(node, ast.Call) and opens_files(named(node.func)):
            found.append(f"calls {named(node.func)}()")
        elif (
            isinstance(node, ast.Name | ast.Attribute)
            and isinstance(node.ctx, ast.Load)
            and node not in called
            and opens_files(named(node))
        ):
            found.append(f"refers to {named(node)}")
        return found

    def file_breaches(tree: ast.AST) -> list[str]:
        # Lo llamado ya sale como "calls": no se cuenta otra vez al nombrarlo.
        called = {node.func for node in ast.walk(tree) if isinstance(node, ast.Call)}
        return [breach for node in ast.walk(tree) for breach in breaches(node, called)]

    return [
        f"{path.relative_to(package)}: {breach}"
        for path in sorted(package.rglob("*.py"))
        for breach in file_breaches(ast.parse(path.read_text()))
    ]


def test_a_strategy_imports_only_what_the_whitelist_allows() -> None:
    # El hash de una estrategia es el de su archivo: una lógica compartida en otro módulo (de
    # strategies/ o de cualquier otro sitio) podría cambiar sin que cambie la prueba, y su
    # resultado sustituiría al anterior sin sumar a M (Cayi, nov-2026: una estrategia, un archivo).
    # Lo mismo un modelo cargado de un archivo (Mod-prueba): reentrenarlo 50 veces daría la misma
    # prueba, M no subiría y la congelada no sellaría sus pesos. Entrenado dentro del run, sus
    # features e hiperparámetros van en `strategy.params` y cada combinación cuenta.
    assert strategy_breaches(Path(strategies.__file__).parent) == [], STRATEGY_LOCK


def test_the_strategy_lock_catches_what_is_off_the_whitelist(tmp_path: Path) -> None:
    # El candado de arriba, con estrategias de prueba que hacen lo que prohíbe.
    bad = {
        # Fuera de la lista, también las que la lista negra de antes no nombraba (Reg-2).
        "boosted.py": "import xgboost\n\nMODEL = xgboost.Booster(model_file='m.json')\n",
        "fetches.py": "import requests\n",
        "pickled.py": "import pickle\n\nMODEL = pickle.loads(b'')\n",
        "from_joblib.py": "from joblib import load\n",
        "net.py": "import torch.nn as nn\n",
        "hidden.py": "import importlib\n\nloader = __import__('pick' + 'le')\n",
        "shared.py": "from cayiforge.strategies.hold import Hold\nfrom . import hold\n",
        # `from padre import hijo` es importar `padre.hijo` (m2): config entra, venue no.
        "parent.py": (
            "from cayiforge.backtest import config\nfrom cayiforge.backtest import venue\n"
        ),
        # Ni un submódulo de lo permitido, ni una librería inofensiva que aún no está: se añade.
        "deep.py": "import pandas.io.parquet\nimport numpy as np\n",
        # Pasan la lista, pero abren archivos: pandas también lee.
        "reads.py": "import pandas as pd\n\nTABLE = pd.read_parquet('f.parquet')\n",
        "renamed.py": "from pandas import read_parquet as table\n\nTABLE = table('f.parquet')\n",
        "opens.py": "def weights(path: str) -> str:\n    return open(path).read()\n",
        "loads.py": (
            "from nautilus_trader.model.data import Bar\n\n"
            "def model(source: object) -> object:\n    return source.load_model('m.txt')\n"
        ),
        # Lo que correría código o abriría un archivo sin llamarlo por su nombre (M2, m1).
        "runs_code.py": "CODE = eval('1')\nexec('x = 1')\nRUN = compile('1', 'f', 'eval')\n",
        "builtins_door.py": (
            "import pandas as pd\n\nOPEN = __builtins__['open']\nALSO = pd.__builtins__\n"
        ),
        "aliased.py": "import pandas as pd\n\nREAD = pd.read_parquet\nRUN = eval\n",
        # Lo que no ve, límite documentado: un nombre construido y lo que lee con otro nombre.
        "slips.py": (
            "import pandas as pd\n\nREAD = getattr(pd, 'read_' + 'parquet')\n"
            "STORE = pd.HDFStore('f.h5')\n"
        ),
        # Con lo que le llega y lo permitido: nada que decir.
        "clean.py": (
            "from decimal import Decimal\n\nimport nautilus_trader\nimport pandas as pd\n"
            "from nautilus_trader.model.data import Bar\n\n"
            "from cayiforge.backtest.exchange_rules import hl_price\n\nFIT = pd.Series.ewm\n"
        ),
    }
    for name, code in bad.items():
        (tmp_path / name).write_text(code)
    assert strategy_breaches(tmp_path) == [
        "aliased.py: refers to read_parquet",
        "aliased.py: refers to eval",
        "boosted.py: imports xgboost",
        "builtins_door.py: refers to __builtins__",
        "builtins_door.py: refers to __builtins__",
        "deep.py: imports pandas.io.parquet",
        "deep.py: imports numpy",
        "fetches.py: imports requests",
        "from_joblib.py: imports joblib",
        "from_joblib.py: imports load()",
        "hidden.py: imports importlib",
        "hidden.py: calls __import__()",
        "loads.py: calls load_model()",
        "net.py: imports torch.nn",
        "opens.py: calls open()",
        "parent.py: imports cayiforge.backtest.venue",
        "pickled.py: imports pickle",
        "reads.py: calls read_parquet()",
        "renamed.py: imports read_parquet()",
        "runs_code.py: calls eval()",
        "runs_code.py: calls exec()",
        "runs_code.py: calls compile()",
        "shared.py: imports cayiforge.strategies.hold",
        "shared.py: imports (relative import)",
    ]


def test_the_simulator_hash_leaves_out_what_does_not_move_results(tmp_path: Path) -> None:
    pkg = tmp_path / "src" / "cayiforge"
    (pkg / "backtest").mkdir(parents=True)
    (pkg / "panel").mkdir()
    lock = '[[package]]\nname = "p"\nversion = "{}"\nsource = {{ editable = "." }}\n'
    (tmp_path / "uv.lock").write_text(lock.format("1"))
    (pkg / "backtest" / "venue.py").write_text("x = 1\n")
    (pkg / "panel" / "api.py").write_text("y = 1\n")
    (pkg / "backtest" / "trials.py").write_text("z = 1\n")

    def simulator() -> str:
        return trials.simulator_sha256(tmp_path)

    before = simulator()
    (pkg / "panel" / "api.py").write_text("y = 2\n")
    (pkg / "backtest" / "trials.py").write_text("z = 2\n")
    (pkg / "backtest" / "venue.py").write_text("x = 1  # comentario\n")
    assert simulator() == before
    (pkg / "backtest" / "venue.py").write_text("x = 2\n")
    assert simulator() != before
    after = simulator()
    (tmp_path / "uv.lock").write_text(lock.format("2"))  # el proyecto no es una dependencia
    assert simulator() == after
    (tmp_path / "uv.lock").write_text(
        lock.format("1").replace("}\n", '}\ndependencies = [{ name = "q" }]\n')
        + '[[package]]\nname = "q"\nversion = "1"\n'
    )
    changed = simulator()
    assert changed != after
    (pkg / "backtest" / "new.py").write_text("")
    assert simulator() != changed  # un módulo nuevo del simulador también cuenta


@pytest.mark.skipif(shutil.which("git") is None, reason="sin git")
def test_the_registry_lives_in_the_main_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    main, worktree = tmp_path / "main", tmp_path / "wt"

    def git(*args: str) -> None:
        subprocess.run(["git", *args], check=True, capture_output=True)

    git("init", "-q", str(main))
    git("-C", str(main), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
        "commit", "-q", "--allow-empty", "-m", "init")  # fmt: skip
    git("-C", str(main), "worktree", "add", "-q", str(worktree))
    assert trials.location(worktree) != main / "trials"  # el conftest lo manda a otro sitio
    monkeypatch.delenv(trials.ENV)
    assert trials.location(worktree) == trials.location(main) == main / "trials"
    assert store.main_worktree(tmp_path) == tmp_path  # fuera de un repo


def test_tests_never_write_the_real_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert trials.location() != store.main_worktree(store.REPO) / "trials"
    # Sin el conftest, ningún test escribe: ni siquiera en un directorio que se le pase.
    monkeypatch.delenv(trials.ENV)
    with pytest.raises(RuntimeError, match="without CAYIFORGE_TRIALS"):
        trials.append({"event": "x"}, tmp_path)
    with pytest.raises(RuntimeError, match="without CAYIFORGE_TRIALS"):
        trials.write_returns("r", pd.Series([0.0]), tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_outside_the_tests_the_registry_is_not_diverted(tmp_path: Path) -> None:
    # Una variable que se queda exportada en una terminal no se lleva las pruebas reales.
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    env[trials.ENV] = str(tmp_path)
    code = "from cayiforge.backtest import trials; print(trials.location())"
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert done.returncode != 0 and "only the tests may divert" in done.stderr
    assert list(tmp_path.iterdir()) == []


def test_a_lost_registry_does_not_start_again(tmp_path: Path) -> None:
    root = tmp_path / "trials"
    (tmp_path / "runs" / ".r1.partial").mkdir(parents=True)  # a medio escribir: no cuenta
    (tmp_path / "runs" / "index.parquet").touch()
    trials.append({"event": "x"}, root)
    (root / trials.LOG).unlink()
    (tmp_path / "runs" / "r1").mkdir()
    with pytest.raises(RuntimeError, match="registry was lost"):
        trials.append({"event": "x"}, root)
    (tmp_path / "runs" / "r1").rmdir()
    (root / "returns").mkdir()
    (root / "returns" / "r1.parquet").touch()
    with pytest.raises(RuntimeError, match="registry was lost"):
        trials.append({"event": "x"}, root)
    assert not (root / trials.LOG).exists()
    (root / trials.LOG).write_bytes(b"")  # vaciado a 0 bytes
    with pytest.raises(RuntimeError, match="registry was lost"):
        trials.append({"event": "x"}, root)
    assert (root / trials.LOG).read_bytes() == b""


YES = trials.CREATE_CONFIRM  # lo que se le pasa a `create` cuando Cayi ha dicho que sí
REPO = store.REPO  # este checkout, antes de que un test ponga otro en su lugar


def checkout(path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Crea en `path` un repo de git que hace de este checkout: su `trials/` es el registro común.

    :returns: ese `trials/`, aún sin crear.
    """
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    monkeypatch.setattr(store, "REPO", path)
    return path / "trials"


@pytest.mark.skipif(shutil.which("git") is None, reason="sin git")
def test_the_common_registry_is_never_started_from_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Rg-lock: en un clon nuevo o en otra máquina, el primer backtest no
    # empieza un registro vacío. Tampoco con el archivo vaciado, ni sin rastros de otro.
    common = checkout(tmp_path / "clone", monkeypatch)
    assert trials.is_common(common) and not trials.is_common(tmp_path / "other")
    refused = "never started from zero.*Restore it from its snapshot.*one research machine"
    with pytest.raises(RuntimeError, match=refused) as lock:
        trials.append({"event": "x"}, common)
    assert not common.exists()
    # A quien se queda bloqueado le manda a Cayi antes de nombrarle cómo se crea uno (M-1).
    message = str(lock.value)
    assert 0 < message.index("ask Cayi before anything else") < message.index("created by hand")
    with pytest.raises(RuntimeError, match=refused):
        trials.read_checked(common)  # lo primero que hacen un run y un barrido
    common.mkdir()
    # Ni sobre un archivo sin ninguna línea que valga (m-4 del revisor): `append` directo lo
    # continuaba, y solo `read_checked` se negaba.
    for content in (b"", b"\n", b"\n\n", b"not json\n", b"not json\nnor this\n"):
        (common / trials.LOG).write_bytes(content)
        with pytest.raises(RuntimeError, match=refused):
            trials.append({"event": "x"}, common)
        with pytest.raises(RuntimeError, match=refused):
            trials.read_checked(common)
        assert (common / trials.LOG).read_bytes() == content
    # Restaurado (el archivo de la foto, puesto a mano), sigue desde donde estaba.
    restored = trials.append({"event": "x"}, tmp_path / "other")  # uno desviado sí empieza solo
    shutil.copy(tmp_path / "other" / trials.LOG, common / trials.LOG)
    after = trials.append({"event": "x"}, common)
    assert after["prev"] == trials.read(common).hashes[0] and restored["prev"] is None
    assert trials.read(common).problems == []


@pytest.mark.skipif(shutil.which("git") is None, reason="sin git")
def test_the_trials_of_a_linked_worktree_is_never_started_either(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # m-3 del revisor del paso del registro: si git falla al situar el registro,
    # `store.main_worktree` devuelve el propio checkout, y `location` da el `trials/` de un
    # worktree enlazado. Si después git contesta, ese ya no era "el común" y se empezaba uno ahí.
    main = tmp_path / "main"
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True)
    commit = ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty"]
    subprocess.run(["git", "-C", str(main), *commit, "-m", "init"], check=True)
    lane = tmp_path / "lane"
    worktree = ["git", "-C", str(main), "worktree", "add", "-q", "-b", "lane", str(lane)]
    subprocess.run(worktree, check=True, capture_output=True)
    monkeypatch.setattr(store, "REPO", lane)
    assert store.main_worktree(lane) == main
    assert trials.is_common(main / "trials") and trials.is_common(lane / "trials")
    assert not trials.is_common(tmp_path / "other" / "trials")
    for common in (main / "trials", lane / "trials"):
        with pytest.raises(RuntimeError, match="never started from zero"):
            trials.append({"event": "x"}, common)
        assert not common.exists()
    # Con git sin contestar, `location` da el del carril, y tampoco se empieza.
    with monkeypatch.context() as m:
        m.setattr(store, "main_worktree", lambda repo: repo)
        with monkeypatch.context() as outside_a_test:
            outside_a_test.delenv(trials.ENV)
            assert trials.location(lane) == lane / "trials"
        with pytest.raises(RuntimeError, match="never started from zero"):
            trials.append({"event": "x"}, lane / "trials")


@pytest.mark.skipif(shutil.which("git") is None, reason="sin git")
def test_a_brand_new_registry_is_created_by_hand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    common = checkout(tmp_path / "clone", monkeypatch)
    # Sin la frase que dice que Cayi lo ha confirmado, no crea, y el mensaje no se la da hecha:
    # está en docs, junto al porqué.
    for confirm in ("", "yes", trials.CREATE_CONFIRM.lower()):
        with pytest.raises(RuntimeError, match="ask Cayi first") as refused:
            trials.create(common, confirm=confirm)
        assert trials.CREATE_CONFIRM not in str(refused.value)
    assert not (common / trials.LOG).exists()
    first = trials.create(common, confirm=YES)
    assert (first["event"], first["prev"], first["checkout"]) == ("created", None, str(store.REPO))
    trials.append({"event": "x"}, common)  # y desde ahí se apunta como siempre
    assert trials.read(common).problems == [] and len(trials.read(common).events) == 2
    assert judge.families(trials.read(common), common) == {}  # la primera línea no es una prueba
    with pytest.raises(RuntimeError, match="already has trials: nothing to create"):
        trials.create(common, confirm=YES)
    assert len(trials.read(common).events) == 2
    # Con algo que restaurar, no crea nada: rastros de un registro perdido, o una foto.
    (common / trials.LOG).unlink()
    (common / "returns").mkdir()
    (common / "returns" / "r1.parquet").touch()
    with pytest.raises(RuntimeError, match="was lost, restore it from its copy"):
        trials.create(common, confirm=YES)
    (common / "returns" / "r1.parquet").unlink()
    trials_demo.snapshot(store.REPO, tmp_path / "other")  # la rama `registro`
    local, remote = trials.SNAPSHOTS
    with pytest.raises(RuntimeError, match=f"there is a snapshot of the registry .{local}."):
        trials.create(common, confirm=YES)
    # En un clon nuevo solo está la del remoto: también cuenta.
    update_ref = ["git", "-C", str(store.REPO), "update-ref"]
    subprocess.run([*update_ref, remote, local], check=True)
    subprocess.run([*update_ref, "-d", local], check=True)
    with pytest.raises(RuntimeError, match=f"there is a snapshot of the registry .{remote}."):
        trials.create(common, confirm=YES)
    assert not (common / trials.LOG).exists()


def git_in(repo: Path, *args: str) -> None:
    """Ejecuta git en `repo`, con un autor de prueba."""
    author = ["-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "-C", str(repo), *author, *args], check=True, capture_output=True)


@pytest.fixture
def origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Un repo que hace de remoto: `main` con dos commits y la rama `registro` con su foto."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")  # sin la config (ni la firma) de nadie
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    path = tmp_path / "origin"
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    for message in ("one", "two"):
        git_in(path, "commit", "-q", "--allow-empty", "-m", message)
    git_in(path, "branch", "registro")
    return path


def cloned(origin: Path, to: Path, *options: str) -> Path:
    """Clona `origin` en `to` (por `file://`, para que `--depth` valga) y devuelve el clon."""
    clone = ["git", "clone", "-q", *options, f"file://{origin}", str(to)]
    subprocess.run(clone, check=True, capture_output=True)
    return to


@pytest.mark.skipif(shutil.which("git") is None, reason="sin git")
def test_no_registry_is_created_in_a_clone_that_did_not_bring_the_snapshot(
    tmp_path: Path, origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # M-1 del revisor del paso del registro: `create` solo miraba las ramas locales, así que en
    # otra máquina, con un clon de una sola rama o superficial, creaba una segunda cadena.
    def refused(clone: Path, why: str) -> None:
        with pytest.raises(RuntimeError, match=why):
            trials.create(clone / "trials", clone, confirm=YES)
        assert not (clone / "trials").exists()

    bring = "bring that branch first .git fetch origin registro:refs/remotes/origin/registro."
    # Un clon entero trae la foto del remoto: hay algo que restaurar.
    whole = cloned(origin, tmp_path / "whole")
    refused(whole, "there is a snapshot of the registry .refs/remotes/origin/registro.")
    # Uno de una sola rama, no: no se sabe si el remoto la tiene.
    single = cloned(origin, tmp_path / "single", "--single-branch")
    assert trials.snapshots(single, ["origin"]) == []
    refused(single, f"does not fetch the branch registro from its remote.*{bring}")
    # Uno superficial, tampoco.
    shallow = cloned(origin, tmp_path / "shallow", "--depth", "1")
    refused(shallow, f"is a shallow clone.*{bring}")
    # Un proyecto que empieza de verdad, con su remoto y sin foto en él, sí crea.
    git_in(origin, "branch", "-D", "registro")
    new = cloned(origin, tmp_path / "new")
    monkeypatch.setattr(store, "REPO", new)
    assert trials.create(new / "trials", new, confirm=YES)["event"] == "created"


@pytest.mark.skipif(shutil.which("git") is None, reason="sin git")
def test_create_sees_which_branches_a_clone_fetches_not_whether_it_fetched_them(
    tmp_path: Path, origin: Path
) -> None:
    # m-1 del revisor-b del paso del registro: el mensaje mandaba pedir todas las ramas (`git
    # remote set-branches origin '*'`) sin traerlas, y con eso solo `create` ya creaba.
    single = cloned(origin, tmp_path / "single", "--single-branch")
    with pytest.raises(RuntimeError, match="does not fetch the branch registro") as refused:
        trials.create(single / "trials", single, confirm=YES)
    advice = "git remote set-branches origin '*' && git fetch origin"
    assert advice in str(refused.value)
    # Con el consejo entero, la foto del remoto llega y hay algo que restaurar.
    git_in(single, "remote", "set-branches", "origin", "*")
    git_in(single, "fetch", "-q", "origin")
    with pytest.raises(RuntimeError, match="there is a snapshot of the registry"):
        trials.create(single / "trials", single, confirm=YES)
    assert not (single / "trials").exists()
    # Con la mitad (pedirlas sin traerlas), crea: ve qué ramas pide el clon, no si se trajeron,
    # y sin preguntar al remoto no se distingue de un proyecto que empieza. Es un límite
    # conocido (docs/backtest.md, "Lo que no cubre"): ahí frena la confirmación de Cayi.
    half = cloned(origin, tmp_path / "half", "--single-branch")
    git_in(half, "remote", "set-branches", "origin", "*")
    assert trials.create(half / "trials", half, confirm=YES)["event"] == "created"


@pytest.mark.skipif(shutil.which("git") is None, reason="sin git")
def test_the_snapshot_and_the_refspec_of_every_remote_count_whatever_its_name(
    tmp_path: Path, origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # m-2 del revisor-b del paso del registro: solo se miraba el remoto `origin`, así que un
    # clon hecho con `git clone --origin upstream` creaba con la foto delante.
    def refused(clone: Path, why: str) -> None:
        with pytest.raises(RuntimeError, match=why):
            trials.create(clone / "trials", clone, confirm=YES)
        assert not (clone / "trials").exists()

    whole = cloned(origin, tmp_path / "whole", "--origin", "upstream")
    refused(whole, "there is a snapshot of the registry .refs/remotes/upstream/registro.")
    # También con una `/` en el nombre del remoto, que el `*` del patrón no cruza.
    slashed = cloned(origin, tmp_path / "slashed", "--origin", "team/up")
    refused(slashed, "there is a snapshot of the registry .refs/remotes/team/up/registro.")
    # Uno de una sola rama: el mensaje nombra ese remoto, también en lo que manda hacer.
    single = cloned(origin, tmp_path / "single", "--origin", "upstream", "--single-branch")
    refused(
        single,
        "does not fetch the branch registro from its remote upstream .remote.upstream.fetch = "
        ".*git fetch upstream registro:refs/remotes/upstream/registro"
        r".*git remote set-branches upstream '\*' && git fetch upstream",
    )
    # Con dos remotos, basta que uno no la traiga; cuando la traen todos y ninguno la tiene, crea.
    git_in(origin, "branch", "-D", "registro")
    new = cloned(origin, tmp_path / "new")
    git_in(new, "remote", "add", "-t", "main", "backup", f"file://{origin}")
    refused(new, "does not fetch the branch registro from its remote backup")
    git_in(new, "remote", "set-branches", "backup", "*")
    git_in(new, "fetch", "-q", "backup")
    monkeypatch.setattr(store, "REPO", new)
    assert trials.create(new / "trials", new, confirm=YES)["event"] == "created"


@pytest.mark.skipif(shutil.which("git") is None, reason="sin git")
def test_create_asks_its_own_repo_whatever_git_dir_it_inherits(
    tmp_path: Path, origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # m-7 del revisor-b del paso del registro: con un GIT_DIR heredado (git se lo exporta a un
    # hook), `create` preguntaba por la foto a ese otro repo, y creaba con la suya delante.
    photo = cloned(origin, tmp_path / "photo")  # con la foto del remoto
    git_in(origin, "branch", "-D", "registro")
    new = cloned(origin, tmp_path / "new")  # un proyecto que empieza: sin foto
    frozen = cloned(origin, tmp_path / "frozen")  # sin foto, con una congelada
    (frozen / trials.FROZEN).mkdir(parents=True)
    (frozen / trials.FROZEN / "grid.json").write_text("{}")
    lane = tmp_path / "lane"
    git_in(frozen, "worktree", "add", "-q", "-b", "lane", str(lane))
    monkeypatch.setenv("GIT_DIR", str(new / ".git"))
    asked = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=photo, capture_output=True,
                           text=True, check=True)  # fmt: skip
    assert asked.stdout.strip() == str(new / ".git")  # sin más, git contesta por el otro
    with pytest.raises(RuntimeError, match="there is a snapshot of the registry"):
        trials.create(photo / "trials", photo, confirm=YES)
    # También el worktree principal, donde están las congeladas, es el de su repo.
    with pytest.raises(RuntimeError, match="grid.json was frozen with a registry"):
        trials.create(lane / "trials", lane, confirm=YES)
    assert not (photo / "trials").exists() and not (lane / "trials").exists()
    monkeypatch.setenv("GIT_DIR", str(photo / ".git"))
    monkeypatch.setattr(store, "REPO", new)
    assert trials.create(new / "trials", new, confirm=YES)["event"] == "created"


@pytest.mark.skipif(shutil.which("git") is None, reason="sin git")
def test_no_registry_is_created_when_git_cannot_say_whether_there_is_a_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # M-1: cualquier fallo de git contaba como "no hay foto". Solo lo es que git conteste que no
    # tiene ninguna.
    common = checkout(tmp_path / "clone", monkeypatch)
    assert trials.snapshots(store.REPO) == []  # un repo sin esa rama: salida 0, sin líneas
    plain = tmp_path / "plain"  # fuera de todo repo: salida 128
    plain.mkdir()
    with pytest.raises(subprocess.CalledProcessError):
        trials.snapshots(plain)
    with pytest.raises(RuntimeError, match="git cannot say whether .* has a snapshot"):
        trials.create(plain / "trials", plain, confirm=YES)
    monkeypatch.setenv("PATH", str(plain))  # sin git en el PATH
    with pytest.raises(RuntimeError, match="git cannot say whether .*FileNotFoundError"):
        trials.create(common, confirm=YES)
    assert not common.exists() and not (plain / "trials").exists()


@pytest.mark.skipif(shutil.which("git") is None, reason="sin git")
def test_no_registry_is_created_in_a_repo_with_frozen_configs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # M-1: una congelada en git prueba que hubo un registro, aunque no esté su foto.
    common = checkout(tmp_path / "clone", monkeypatch)
    frozen = store.REPO / trials.FROZEN
    frozen.mkdir(parents=True)
    (frozen / "grid.json").write_text("{}")
    with pytest.raises(RuntimeError, match="grid.json was frozen with a registry, so one exists"):
        trials.create(common, confirm=YES)
    assert not common.exists()
    (frozen / "grid.json").unlink()
    assert trials.create(common, confirm=YES)["event"] == "created"


def test_which_fetch_refspecs_bring_the_registry_branch() -> None:
    branch = trials.SNAPSHOTS[0]
    assert trials.covers(["+refs/heads/*:refs/remotes/origin/*"], branch)  # un clon normal
    assert trials.covers(["+refs/heads/main:refs/remotes/origin/main",
                          "+refs/heads/registro:refs/remotes/origin/registro"], branch)  # fmt: skip
    assert not trials.covers(["+refs/heads/main:refs/remotes/origin/main"], branch)
    assert not trials.covers([], branch)
    excluded = ["+refs/heads/*:refs/remotes/origin/*", "^refs/heads/registro"]
    assert not trials.covers(excluded, branch)


def test_a_run_saved_but_without_its_index_is_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(store, "rebuild_index", broken)
    catalog = make_catalog(tmp_path / "catalog", [10_000.0, 10_100.0, 10_050.0] * 24)
    path = toml(tmp_path / "c.toml", catalog, "2026-01-01", "2026-01-04")
    with pytest.raises(OSError, match="No space"):
        sweep.run_one(path, tmp_path / "runs")
    (result,) = events("result")
    assert result["status"] == "ok"  # guardado: cuenta en M aunque falle el índice
    assert (tmp_path / "runs" / result["run_id"] / "metrics.json").is_file()


def test_a_run_that_could_not_be_saved_is_not_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_: object, **__: object) -> Path:
        raise OSError("No space left on device")

    catalog = make_catalog(tmp_path / "catalog", [10_000.0, 10_100.0, 10_050.0] * 24)
    path, runs = toml(tmp_path / "c.toml", catalog, "2026-01-01", "2026-01-04"), tmp_path / "runs"
    with monkeypatch.context() as m:
        m.setattr(store, "save", full)
        with pytest.raises(OSError, match="No space"):
            sweep.run_one(path, runs)
    (result,) = events("result")
    assert result["status"] == "error" and result["error"].startswith("OSError: No space")
    # Ni `ok` sin su directorio ni una prueba que se pierde sin que se note: el fallo lleva su
    # fase y los días que corrió, y su familia no se congela hasta repetirlo.
    assert result["phase"] == "save" and result["window"] is not None
    assert not (runs / result["run_id"]).exists()
    assert trials.unrepeated_failures(trials.read()) == {"f": [result["run_id"]]}
    saved = sweep.run_one(path, runs)  # con sitio en el disco
    assert (saved / "run.json").is_file()
    assert trials.unrepeated_failures(trials.read()) == {}
    (family,) = judge.families(trials.read()).values()
    assert (family.m, family.failed) == (1, 1)  # la repetida cuenta; nada se anuló


def test_the_data_hash_follows_only_the_rows_the_run_read(tmp_path: Path) -> None:
    closes = [10_000.0, 10_100.0, 10_050.0] * 24
    a = make_catalog(tmp_path / "a", closes)
    grown = make_catalog(tmp_path / "grown", closes + [10_200.0] * 24)  # una ingesta después
    edited = make_catalog(tmp_path / "edited", [*closes[:10], 10_001.0, *closes[11:]])
    # Las mismas filas en dos archivos, y el instrumento con otras horas (las renueva la ingesta).
    split = ParquetDataCatalog(str(tmp_path / "split"))
    described = CryptoPerpetual.to_dict(INST)
    split.write_data([CryptoPerpetual.from_dict({**described, "ts_event": 5, "ts_init": 5})])
    bars = ParquetDataCatalog(a).bars()
    split.write_data(bars[:30])
    split.write_data(bars[30:])
    split.write_data(ParquetDataCatalog(a).query(FundingRateUpdate))
    assert len(list((tmp_path / "split" / "data" / "bar").rglob("*.parquet"))) == 2

    def read(catalog: str) -> runner.Result:
        cfg = run_config(catalog, 1, 1)
        return runner.run(dataclasses.replace(
            cfg, data=dataclasses.replace(cfg.data, start="2026-01-01", end="2026-01-03")
        ))  # fmt: skip

    first, again, other, apart = (read(c) for c in (a, grown, edited, str(tmp_path / "split")))
    assert first.data_read_sha256 == again.data_read_sha256 == apart.data_read_sha256
    assert [d["sha256"] for d in first.data] != [d["sha256"] for d in again.data]
    assert other.data_read_sha256 != first.data_read_sha256
    assert events("result")[0]["data_read_sha256"] == first.data_read_sha256
    assert "data_sha256" not in events("result")[0]


def test_the_data_hash_follows_the_funding_and_the_execution_bars(tmp_path: Path) -> None:
    def catalog(
        name: str, rate_at: int | None = None, minute_at: int | None = None, since: int = 1
    ) -> str:
        """Escribe 6 horas con su funding (desde la hora `since`) y sus minutos.

        Con un rate o un minuto cambiado donde se pida.
        """
        path = make_catalog(tmp_path / name, [10_000.0] * 6, funding_rate=None)
        funding = []
        for hour in range(since, 7):  # como make_catalog: tras cada cierre
            ts = (T0 + pd.Timedelta(hours=hour, milliseconds=48)).value
            rate = Decimal("0.001" if hour == rate_at else "0")
            funding.append(FundingRateUpdate(HL, rate, interval=60, ts_event=ts, ts_init=ts))
        ParquetDataCatalog(path).write_data(funding)
        closes = pd.Series(10_000.0, index=pd.date_range(T0, periods=360, freq="1min"))
        if minute_at is not None:
            closes.iloc[minute_at] = 10_001.0
        candles = pd.DataFrame(
            {"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1000.0}
        )
        ParquetDataCatalog(path).write_data(candles_to_bars(candles, INST, INTERVALS["1m"]))
        return path

    def read(path: str) -> str:
        cfg = run_config(path, 1, 1, execution_bar="1m")
        data = dataclasses.replace(cfg.data, start="2026-01-01T00:00", end="2026-01-01T04:00")
        return runner.run(dataclasses.replace(cfg, data=data)).data_read_sha256

    base = read(catalog("base"))
    assert read(catalog("rate-outside", rate_at=6)) == base  # después del tramo
    assert read(catalog("rate-inside", rate_at=2)) != base
    assert read(catalog("minute-inside", minute_at=150)) != base
    assert read(catalog("minute-outside", minute_at=300)) == base
    # Antes del tramo: no se lee, pero dice desde cuándo hay funding de Hyperliquid (hl_start).
    assert read(catalog("earlier-funding", since=0)) != base


def test_the_rows_hash_ignores_order_and_files_but_not_values(tmp_path: Path) -> None:
    def table(ts: list[int], prices: list[int], nexts: list[int | None]) -> pa.Table:
        return pa.table({
            "price": pa.array([p.to_bytes(16, "little") for p in prices], pa.binary(16)),
            "next": pa.array(nexts, pa.uint64()),
            "ts_init": pa.array(ts, pa.uint64()),
        })  # fmt: skip

    def rows_sha(*tables: pa.Table) -> str:
        files = []
        for n, t in enumerate(tables):
            files.append(tmp_path / f"{len(list(tmp_path.iterdir()))}-{n}.parquet")
            pq.write_table(t, files[-1])
        return store.rows_sha256(files, "ts_init", 1, 3)

    rows = ([1, 2, 3], [10, 20, 30], [None, 5, None])
    base = rows_sha(table(*rows))
    assert rows_sha(table([3, 2, 1], [30, 20, 10], [None, 5, None])) == base  # en otro orden
    assert rows_sha(table([1], [10], [None]), table([2, 3], [20, 30], [5, None])) == base
    assert rows_sha(table([0, *rows[0], 4], [9, *rows[1], 40], [1, *rows[2], 2])) == base
    assert rows_sha(table([1, 2, 3], [10, 21, 30], [None, 5, None])) != base
    assert rows_sha(table([1, 2, 3], [10, 20, 30], [None, None, None])) != base


def events(kind: str) -> list[dict]:
    """Devuelve los eventos `kind` del registro de los tests."""
    return [e for e in trials.read().events if e["event"] == kind]


def toml(path: Path, catalog: str, start: str, end: str, exposure: float = 1.0) -> Path:
    """Escribe la config TOML de un Hold en 1h sobre `catalog`."""
    path.write_text(
        f'name = "t"\nfamily = "f"\n[data]\ninstrument = "BTCUSDT-PERP.BINANCE"\nbar = "1h"\n'
        f'execution_bar = "1h"\ncatalog = "{catalog}"\nstart = "{start}"\nend = "{end}"\n'
        f'[strategy]\npath = "cayiforge.strategies.hold:Hold"\n'
        f"params = {{ exposure = {exposure} }}\n"
    )
    return path


def test_a_run_leaves_its_launch_its_result_and_its_returns(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path / "catalog", [10_000.0, 10_100.0, 10_050.0] * 24)
    cfg = toml(tmp_path / "c.toml", catalog, "2026-01-01", "2026-01-04")
    run_dir = sweep.run_one(cfg, tmp_path / "runs")

    (launch,), (result,) = events("launch"), events("result")
    assert launch["run_id"] == result["run_id"] == run_dir.name
    assert launch["family"] == "f" and launch["config"]["data"]["start"] == "2026-01-01"
    assert launch["source"] == str(cfg)
    assert json.loads((run_dir / "run.json").read_text())["trials"] == str(trials.location())
    assert launch["strategy_sha256"] == result["strategy_sha256"]
    assert result["status"] == "ok" and result["error"] is None
    resolved = config.load(run_dir / "config.json")
    assert result["trial_key"] == trials.trial_key(resolved, result["strategy_sha256"])
    # Y la misma sin el código, con lo resuelto: reconoce la copia de una demo (freeze.elsewhere).
    hold = (Path(strategies.__file__).parent / "hold.py").read_text()
    defaults = trials.config_defaults(hold, resolved.strategy.path)
    assert defaults == {"exposure": 1.0}  # los de su clase de config, también los no pedidos
    assert result["codeless_key"] == trials.codeless_key(resolved, defaults) != result["trial_key"]
    # Los días que corrió, que no son los pedidos: de la primera barra a la última más una hora.
    assert result["window"] == {"start": resolved.data.start, "end": resolved.data.end}
    assert result["window"]["start"] == "2026-01-01T01:00:00+00:00"
    assert result["simulator_sha256"] == trials.simulator_sha256()
    daily = pd.read_parquet(trials.location() / result["returns"])["return"]
    assert len(daily) == result["t"] == 3
    m = json.loads((run_dir / "metrics.json").read_text())
    assert result["psr"] == pytest.approx(m["psr"])  # sin liquidación, las mismas rentabilidades
    assert result["total_return"] == pytest.approx(m["total_return"])
    assert trials.read().problems == []


def test_a_failed_run_leaves_its_error_and_fails(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path / "catalog", [10_000.0] * 5)
    cfg = toml(tmp_path / "c.toml", catalog, "2027-01-01", "2027-02-01")  # sin barras
    cmd = [sys.executable, "-m", "cayiforge.backtest", "--runs-dir", str(tmp_path), "run", str(cfg)]
    assert subprocess.run(cmd, capture_output=True).returncode != 0
    (launch,), (result,) = events("launch"), events("result")
    assert launch["run_id"] == result["run_id"]
    assert result["status"] == "error" and result["error"].startswith("MissingData: no ")
    assert (result["phase"], result["trial_key"]) == ("prepare", None)  # los datos, al preparar
    assert result["window"] is None  # no llegó a tener días que correr


def test_parameters_the_strategy_rejects_fail_while_preparing(tmp_path: Path) -> None:
    # Esa config no puede dar resultado nunca: si cayera en `simulate`, bloquearía su familia.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    sma = dataclasses.replace(
        cfg.strategy, path="cayiforge.strategies.sma_cross:SmaCross", params={"fast": 5, "slow": 2}
    )
    with pytest.raises(ValueError, match="must be less than slow"):
        runner.run(dataclasses.replace(cfg, strategy=sma))
    (result,) = events("result")
    assert (result["phase"], result["trial_key"]) == ("prepare", None)
    assert trials.unrepeated_failures(trials.read()) == {}


def test_ctrl_c_leaves_the_run_aborted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(*_: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "simulate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        runner.run(run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1))
    assert events("result")[0]["status"] == "aborted"


def own_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str) -> config.RunConfig:
    """Una config de Hold con su propio módulo, copia de hold.py, que el test puede editar.

    `module` ha de ser único en la sesión: el hash de lo cargado se guarda por proceso.
    """
    hold = Path(runner.__file__).parents[1] / "strategies" / "hold.py"
    (tmp_path / f"{module}.py").write_text(hold.read_text())
    monkeypatch.syspath_prepend(str(tmp_path))
    cfg = run_config(make_catalog(tmp_path / "catalog", [10_000.0, 10_100.0] * 36), 1, 1)
    return dataclasses.replace(
        cfg, strategy=dataclasses.replace(cfg.strategy, path=f"{module}:Hold")
    )


def edit(path: Path) -> None:
    """Cambia la lógica de un módulo: añade una asignación al final."""
    path.write_text(path.read_text() + "\nEDITED = 1\n")


def test_code_edited_during_the_run_leaves_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold = own_hold(tmp_path, monkeypatch, "hold_edited_mid_run")
    simulate = runner.simulate

    def simulate_then_edit(
        prepared: runner.Prepared, run_id: str, started: pd.Timestamp
    ) -> runner.Result:
        result = simulate(prepared, run_id, started)  # con el código de antes
        edit(tmp_path / "hold_edited_mid_run.py")
        return result

    monkeypatch.setattr(runner, "simulate", simulate_then_edit)
    runner.run(hold)
    (result,) = events("result")
    assert result["status"] == "error"
    assert result["error"] == "code changed during the run: strategy; run it again"


def test_a_process_that_loaded_the_strategy_does_not_trust_the_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Como un barrido con --jobs 1: el segundo run usa el módulo ya importado, no el editado.
    cfg = own_hold(tmp_path, monkeypatch, "hold_edited_between_runs")
    runner.run(cfg)
    edit(tmp_path / "hold_edited_between_runs.py")
    runner.run(cfg)
    assert [r["status"] for r in events("result")] == ["ok", "error"]


def test_a_strategy_imported_before_its_hash_leaves_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Otro código (una estrategia que hereda de ella) la importó, y después se editó en disco.
    cfg = own_hold(tmp_path, monkeypatch, "hold_imported_before")
    importlib.import_module("hold_imported_before")
    edit(tmp_path / "hold_imported_before.py")
    runner.run(cfg)
    (launch,) = events("launch")
    (result,) = events("result")
    assert launch["strategy_sha256"] is None and result["status"] == "error"
    assert result["error"] == (
        "the strategy was imported before its hash was taken: run it in a new process"
    )
    assert result["window"] == trials.window(runner.prepare(cfg).used)  # sin clave, pero con días


def test_the_command_line_fails_when_the_registry_records_the_run_as_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # El run simula y se guarda, pero el registro lo apunta como `error` (fase `record`): `run`
    # salía con 0, como si hubiera un resultado.
    cfg = own_hold(tmp_path, monkeypatch, "hold_edited_between_cli_runs")
    path, runs = tmp_path / "config.json", tmp_path / "runs"
    path.write_text(json.dumps(cfg.to_dict()))
    shown = ("display.width", "display.max_columns", "display.max_rows")
    # La CLI las cambia para todo el proceso: el contexto las devuelve al salir.
    with pd.option_context(*[x for key in shown for x in (key, pd.get_option(key))]):
        cli.main(["--runs-dir", str(runs), "run", str(path)])  # el primero, bien: sale con 0
        edit(tmp_path / "hold_edited_between_cli_runs.py")
        capsys.readouterr()
        with pytest.raises(SystemExit) as refused:
            cli.main(["--runs-dir", str(runs), "run", str(path)])
    ok, failed = events("result")
    assert (ok["status"], failed["status"], failed["phase"]) == ("ok", "error", "record")
    assert refused.value.code == (
        f"error: the registry did not record {failed['run_id']} as a result: code changed during "
        f"the run: strategy; run it again. Its run is kept in {runs / failed['run_id']}"
    )
    # El directorio del run se queda, y la terminal lo sigue diciendo antes del error.
    assert (runs / failed["run_id"] / "run.json").exists()
    assert capsys.readouterr().out.startswith(f"{runs / failed['run_id']}\n")


def test_a_sweep_fails_when_the_registry_records_a_combination_as_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Revisor del paso 2 de la incubación, m-1: la estrategia editada entre dos combinaciones deja
    # las dos apuntadas como `error` (fase `record`), y `sweep` salía con 0 listándolas como runs.
    cfg = own_hold(tmp_path, monkeypatch, "hold_edited_between_combinations")
    path, runs = tmp_path / "s.toml", tmp_path / "runs"
    path.write_text(
        f'name = "s"\nfamily = "f"\n[data]\ninstrument = "{cfg.data.instrument}"\nbar = "1h"\n'
        f'execution_bar = "1h"\ncatalog = "{cfg.data.catalog}"\nstart = "2026-01-01"\n'
        'end = "2026-01-03"\n[account]\nmargin_mode = "cross"\n'
        f'[strategy]\npath = "{cfg.strategy.path}"\n'
        '[sweep]\n"strategy.params.exposure" = [1, 2]\n'
    )
    simulate = runner.simulate

    def simulate_then_edit(
        prepared: runner.Prepared, run_id: str, started: pd.Timestamp
    ) -> runner.Result:
        result = simulate(prepared, run_id, started)
        if prepared.cfg.strategy.params["exposure"] == 1:  # tras la 1.ª, antes de apuntarla
            edit(tmp_path / "hold_edited_between_combinations.py")
        return result

    monkeypatch.setattr(runner, "simulate", simulate_then_edit)
    shown = ("display.width", "display.max_columns", "display.max_rows")
    with pd.option_context(*[x for key in shown for x in (key, pd.get_option(key))]):
        with pytest.raises(SystemExit) as refused:
            cli.main(["--runs-dir", str(runs), "sweep", str(path)])
    first, second = events("result")
    assert [(e["status"], e["phase"]) for e in (first, second)] == [("error", "record")] * 2
    why = "code changed during the run: strategy; run it again"
    assert refused.value.code == "failed:\n" + "\n".join(
        f"the registry did not record {e['run_id']} as a result: {why}. "
        f"Its run is kept in {runs / e['run_id']}"
        for e in (first, second)
    )
    # Lo de siempre se escribe antes: los runs, que se quedan, y la tabla de la familia.
    out = capsys.readouterr().out
    assert out.startswith(f"{runs / first['run_id']}\n{runs / second['run_id']}\n")
    assert "error or aborted: 2" in out
    assert all((runs / e["run_id"] / "run.json").exists() for e in (first, second))


def test_a_run_without_a_result_in_the_registry_is_an_error(tmp_path: Path) -> None:
    # Revisor del paso 2 de la incubación, m-6: la rama sin evento `result` del run.
    run_dir = tmp_path / "runs" / "never-recorded"
    assert cli.recorded_errors([run_dir]) == {
        run_dir: "the registry did not record never-recorded as a result: it has no result "
        f"there. Its run is kept in {run_dir}"
    }


def test_a_simulator_edited_during_the_run_leaves_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    simulate = runner.simulate

    def simulate_then_edit(
        prepared: runner.Prepared, run_id: str, started: pd.Timestamp
    ) -> runner.Result:
        result = simulate(prepared, run_id, started)
        monkeypatch.setattr(trials, "simulator_sha256", lambda: "edited")
        return result

    monkeypatch.setattr(runner, "simulate", simulate_then_edit)
    runner.run(run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1))
    assert events("result")[0]["error"] == "code changed during the run: simulator; run it again"


def test_a_liquidated_run_counts_with_flat_days_until_the_end(tmp_path: Path) -> None:
    # Liquida en la 4.ª hora del primer día; el rango sigue dos días más.
    closes = [10_000.0, 9_500.0, 9_200.0, 9_100.0] + [9_500.0] * 68
    r = runner.run(run_config(make_catalog(tmp_path, closes), leverage=11, exposure=exact(10)))
    assert r.liquidation is not None
    (result,) = events("result")
    assert result["status"] == "liquidated"
    daily = pd.read_parquet(trials.location() / result["returns"])["return"]
    assert daily.index[0] == T0 + pd.Timedelta("1D")
    assert daily.index[-1] == (T0 + pd.Timedelta(hours=72)).ceil("1D")
    assert (daily.iloc[1:] == 0).all() and daily.iloc[0] < -0.5


def test_a_new_family_copying_a_strategy_is_warned_at_launch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    runner.run(cfg)
    runner.run(cfg)
    assert "new family" not in capsys.readouterr().err
    runner.run(dataclasses.replace(cfg, family="copy"))
    assert "new family 'copy' starts with the same strategy code as family 'test'" in (
        capsys.readouterr().err
    )
    runner.run(dataclasses.replace(cfg, family="copy"))
    assert "new family" not in capsys.readouterr().err  # solo al arrancar


def test_a_demo_family_is_neither_a_clone_nor_the_origin_of_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Qué se puede lanzar en una demo lo prueba el test de Pd-5: aquí, un Hold cualquiera.
    monkeypatch.setattr(trials, "check_demo_launch", lambda *_: None)
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    runner.run(dataclasses.replace(cfg, family="panel-demo"))
    # La primera familia de verdad que lanza la misma estrategia después de una demo, sin aviso.
    runner.run(cfg)
    runner.run(dataclasses.replace(cfg, family="panel-demo"))
    assert "new family" not in capsys.readouterr().err
    # Ni la demo lanzada después de la de verdad es copia suya.
    launches = [e for e in trials.read().events if e["event"] == "launch"]
    assert trials.clone_of("panel-demo", launches[1:]) is None
    judged = judge.families(trials.read())
    assert not any("same strategy code" in w for f in judged.values() for w in f.warnings)
    # Una copia de verdad sigue avisando, aunque haya una demo entre medias.
    runner.run(dataclasses.replace(cfg, family="copy"))
    assert "same strategy code as family 'test'" in capsys.readouterr().err


def test_a_launch_with_other_assumptions_warns_that_its_family_will_not_freeze(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # R-1 (b): al lanzar, cuando aún se puede fijar `start` y `end`.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)  # sin slippage y en 1h
    # Sobre el catálogo de verdad: el aviso de otro catálogo tiene su test, abajo.
    monkeypatch.setattr(trials, "real_catalog", lambda: str(tmp_path.resolve()))
    trials.record_launch(cfg, "r1")
    assert capsys.readouterr().err == (
        "warning: other assumptions than the defaults (venue.slippage_bps = 0.0 (default 1.5); "
        "data.execution_bar = '1h' (default '1m')): while this result counts, family 'test' "
        "cannot be frozen. It is cleared by running it again with the defaults as the same "
        "trial: the same days, strategy code and resolved parameters. This config leaves "
        "data.start or data.end open: in that rerun, set data.end to where this run ends (the "
        "window of its result), and data.start if it is open, or a catalog that has grown makes "
        "it a new trial and this result keeps counting.\n"
    )
    # Con los dos pedidos, sin el consejo; y con los supuestos por defecto, sin aviso.
    trials.record_launch(fixed_window(cfg), "r2")
    err = capsys.readouterr().err
    assert "family 'test' cannot be frozen" in err and "open" not in err
    data = dataclasses.replace(cfg.data, execution_bar="1m")
    defaults = dataclasses.replace(cfg, venue=config.Venue(), data=data)
    trials.record_launch(defaults, "r3")
    assert capsys.readouterr().err == ""
    # En un barrido, una vez: todas sus combinaciones llevan los mismos supuestos.
    trials.record_launch(cfg, "s-000", "s1")
    assert "cannot be frozen" in capsys.readouterr().err
    trials.record_launch(cfg, "s-001", "s1")
    assert capsys.readouterr().err == ""
    # En una familia de demostración no hay nada que congelar.
    monkeypatch.setattr(trials, "check_demo_launch", lambda *_: None)
    trials.record_launch(dataclasses.replace(cfg, family="panel-demo"), "d1")
    assert capsys.readouterr().err == ""


def test_a_launch_with_other_hyperliquid_rules_than_todays_warns_what_it_will_cost(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fam-1 = b y Cand-1 = a: con un `[rules]` a mano, o desde el config.json de
    # un run de antes de un cambio. Se dice al lanzar, cuando aún se puede fijar la ventana.
    toy = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    data = dataclasses.replace(toy.data, execution_bar="1m")
    cfg = fixed_window(dataclasses.replace(toy, venue=config.Venue(), data=data))
    monkeypatch.setattr(trials, "real_catalog", lambda: str(tmp_path.resolve()))
    # Dos cambios de Hyperliquid antes del de hoy: el maker más alto, luego el taker más bajo.
    today = hl_rules.current()
    past = [
        today | {"since": "2024-01-01", "maker_fee": 0.0005},
        today | {"since": "2024-06-01", "taker_fee": 0.0004},
    ]
    monkeypatch.setattr(hl_rules, "rows", lambda path=None: [*past, today])
    trials.record_launch(cfg, "r1")
    assert capsys.readouterr().err == ""
    same = " as the same trial: the same days, strategy code and resolved parameters.\n"
    cheap = dataclasses.replace(cfg, rules=dataclasses.replace(cfg.rules, taker_fee=0.0004))
    trials.record_launch(cheap, "r2")
    assert capsys.readouterr().err == (
        "warning: other Hyperliquid rules than today's (rules.taker_fee = 0.0004 (today "
        "0.00045)): they are cheaper than today's, so while this result counts, family 'test' "
        "cannot be frozen. It is cleared by running it again with today's rules" + same
    )
    # Unas escritas a mano, de ninguna fila, también si son más duras (revisor de la tanda B,
    # M-1): Fam-1 = b es para los cambios oficiales de Hyperliquid.
    hand = dataclasses.replace(cfg, rules=dataclasses.replace(cfg.rules, taker_fee=0.0045))
    trials.record_launch(hand, "r4")
    assert capsys.readouterr().err == (
        "warning: other Hyperliquid rules than today's (rules.taker_fee = 0.0045 (today "
        "0.00045)): they are no row of hl_rules.toml (written by hand?), so while this result "
        "counts, family 'test' cannot be frozen. It is cleared by running it again with today's "
        "rules" + same
    )
    hard = dataclasses.replace(cfg, rules=dataclasses.replace(cfg.rules, maker_fee=0.0005))
    trials.record_launch(hard, "r3")
    assert capsys.readouterr().err == (
        "warning: other Hyperliquid rules than today's (rules.maker_fee = 0.0005 (today "
        "0.00015)): they are harder than today's, so this result can set the bar of family "
        "'test', but it cannot be frozen itself. To freeze it, run it again with today's rules"
        + same
    )
    # Con la ventana abierta, el consejo de fijarla; en un barrido, una vez; y en una familia de
    # demostración no hay nada que congelar.
    open_ = dataclasses.replace(cheap, data=dataclasses.replace(cheap.data, end=None))
    trials.record_launch(open_, "s-000", "s1")
    assert "leaves data.start or data.end open" in capsys.readouterr().err
    trials.record_launch(open_, "s-001", "s1")
    assert capsys.readouterr().err == ""
    monkeypatch.setattr(trials, "check_demo_launch", lambda *_: None)
    trials.record_launch(dataclasses.replace(cheap, family="panel-demo"), "d1")
    assert capsys.readouterr().err == ""


def test_a_launch_on_another_catalog_warns_that_its_family_will_not_freeze(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reg-1: `freeze` exige el catálogo de verdad a toda la familia, y la
    # salida (repetir sobre el de verdad) solo vale si sale la misma prueba. Se dice al lanzar.
    toy = run_config(make_catalog(tmp_path / "toy", [10_000.0] * 3), 1, 1)
    data = dataclasses.replace(toy.data, execution_bar="1m")
    cfg = dataclasses.replace(toy, venue=config.Venue(), data=data)  # los supuestos por defecto
    real = trials.real_catalog()
    assert real == str((store.main_worktree(store.REPO) / "data" / "catalog").resolve())
    trials.record_launch(cfg, "r1")
    warning = (
        f"warning: this run is on the catalog '{tmp_path}/toy', not on the real one ('{real}'): "
        "while this result counts, family 'test' cannot be frozen. It is cleared by running it "
        "again on the real catalog as the same trial: the same days, strategy code and resolved "
        "parameters (a grid resolves its range from the days before data.start, so those must "
        "be the same in both catalogs). Otherwise this result counts for good."
    )
    assert capsys.readouterr().err == (
        warning + " This config leaves data.start or data.end open: in that rerun, set data.end "
        "to where this run ends (the window of its result), and data.start if it is open, or a "
        "catalog that has grown makes it a new trial and this result keeps counting.\n"
    )
    # Con `start` y `end` pedidos, sin ese consejo. Y antes que el aviso de los supuestos.
    trials.record_launch(fixed_window(cfg), "r2")
    assert capsys.readouterr().err == warning + "\n"
    trials.record_launch(fixed_window(toy), "r3")
    first, second = capsys.readouterr().err.splitlines()
    assert first == warning and second.startswith("warning: other assumptions than the defaults")
    # En un barrido, una vez; y en una familia de demostración no hay nada que congelar.
    trials.record_launch(cfg, "s-000", "s1")
    assert "not on the real one" in capsys.readouterr().err
    trials.record_launch(cfg, "s-001", "s1")
    assert capsys.readouterr().err == ""
    monkeypatch.setattr(trials, "check_demo_launch", lambda *_: None)
    trials.record_launch(dataclasses.replace(cfg, family="panel-demo"), "d1")
    assert capsys.readouterr().err == ""
    # Sobre el de verdad, nada: se compara la ruta resuelta, la que apunta el lanzamiento.
    monkeypatch.setattr(trials, "real_catalog", lambda: str((tmp_path / "toy").resolve()))
    monkeypatch.chdir(tmp_path)
    relative = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, catalog="toy"))
    trials.record_launch(relative, "r4")
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "name",
    ["Panel-Demo", "PANEL-DEMO", "panel-demo ", " panel-demo", "panel demo", "grid\n", "-grid",
     "grid/2", "ñu"],
)  # fmt: skip
def test_a_family_name_that_is_not_plain_is_refused_at_launch(tmp_path: Path, name: str) -> None:
    # Pd-4: un nombre casi igual a otro abriría otra familia, con su M a cero.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    with pytest.raises(ValueError, match="a family name is lowercase letters, digits"):
        runner.run(dataclasses.replace(cfg, family=name))
    assert trials.read().events == []  # no llegó a lanzarse: no apunta nada


def test_plain_family_names_launch() -> None:
    for name in ("grid", "sma-cross", "panel-demo", "panel_demo", "grid-neutral.4h", "4h"):
        trials.check_family(name)


DEMOS = Path(__file__).resolve().parents[1] / "configs" / "demo"
# Las configs de demostración, por el sha256 de su archivo (Cayi, 2026-11-26, Pd-5 = "a'"): lo
# único que se lanza en una familia de demostración. Cambiar una, o añadir otra, es editar esta
# lista y la de trials.DEMO_CONFIGS, a la vista de la revisión.
PINNED_DEMOS = {
    "panel_demo_backstop.toml": "4c409f20efe0568a6173bf35d1d207980993f4e29024ae42b93940322c35795f",
    "panel_demo_market.toml": "ce967fe823d19b0994f2bd56d740752dd0d1eef472beca2a9ab22d8cd086867e",
    "panel_demo_stop.toml": "1e937859abe8aeaabff73d0254b42ec72771346b0128312f75a77cfffdcc8819",
}


def test_the_demo_configs_are_pinned_by_their_sha256() -> None:
    files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in DEMOS.iterdir()}
    assert files == PINNED_DEMOS == trials.DEMO_CONFIGS
    assert {config.load(DEMOS / name).family for name in files} == {"panel-demo"}
    # La lista de familias, entera: añadir una de verdad le quitaría el aviso de copia.
    assert trials.DEMO_FAMILIES == ("panel-demo",)


def test_a_demo_family_only_launches_its_pinned_configs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pd-5 = a': si no, se podría explorar una estrategia en la demo y llevarse
    # la mejor a una familia de verdad, con M = 1 y sin aviso de copia.
    stop = DEMOS / "panel_demo_stop.toml"
    cfg = config.load(stop)
    trials.record_launch(cfg, "r1", source=stop)
    trials.record_launch(cfg, "r2", source=stop)  # repetir una de la lista sí se puede
    monkeypatch.chdir(DEMOS.parents[1])  # como desde la línea de comandos, con la ruta relativa
    trials.record_launch(cfg, "r3", source=Path("configs/demo/panel_demo_stop.toml"))
    copy = tmp_path / "copy.toml"  # los mismos bytes en otro sitio: es la misma config
    shutil.copy(stop, copy)
    trials.record_launch(config.load(copy), "r4", source=copy)

    edited = tmp_path / "panel_demo_stop.toml"  # retocada, o sin commitear
    edited.write_text(stop.read_text().replace("levels = 20", "levels = 21"))
    new = toml(tmp_path / "new.toml", "data/catalog", "2026-01-01", "2026-01-04")
    new.write_text(new.read_text().replace('family = "f"', 'family = "panel-demo"'))
    leveraged = dataclasses.replace(cfg, account=dataclasses.replace(cfg.account, leverage=5.0))
    gone = tmp_path / "gone.toml"
    refused = [
        ("no sweeps", cfg, "s1", stop),
        ("launch one of them from its file", cfg, None, None),
        ("panel_demo_stop.toml is not one of them, or it was edited", config.load(edited), None,
         edited),
        ("new.toml is not one of them, or it was edited", config.load(new), None, new),
        ("what is launched is not the config of", leveraged, None, stop),  # cambiada en memoria
        ("gone.toml cannot be read", cfg, None, gone),
    ]  # fmt: skip
    rule = "in the demonstration family 'panel-demo' only the configs of configs/demo/ are launched"
    for why, launched, sweep_id, source in refused:
        with pytest.raises(ValueError, match=f"{rule}.*{why}"):
            trials.record_launch(launched, "x", sweep_id, source)
    # Tampoco por el runner, que no llega a apuntar nada.
    hold = run_config(make_catalog(tmp_path / "catalog", [10_000.0] * 3), 1, 1)
    with pytest.raises(ValueError, match=rule):
        runner.run(dataclasses.replace(hold, family="panel-demo"))
    assert [e["run_id"] for e in trials.read().events] == ["r1", "r2", "r3", "r4"]
    # En cualquier otra familia, la misma config se lanza sin más (y Pd-4 no la deja congelar).
    trials.record_launch(dataclasses.replace(cfg, family="grid-monthly"), "r5", source=edited)


def test_the_trials_command_shows_each_family(tmp_path: Path) -> None:
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    runner.run(cfg)
    runner.run(dataclasses.replace(cfg, family="other"))
    text = cli.show_trials(None)
    assert "family test: M = 1 trials (all BTC perp: 1)" in text
    assert "family other: M = 1 trials (all BTC perp: 1)" in text
    assert "family other" not in cli.show_trials("test")
    with pytest.raises(SystemExit, match="no family 'nope'; there are: test, other"):
        cli.show_trials("nope")


def test_a_registry_that_lost_its_tail_refuses_the_next_launch(tmp_path: Path) -> None:
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    runner.run(cfg)
    log = trials.location() / trials.LOG
    kept = log.read_bytes()
    runner.run(cfg)
    log.write_bytes(kept)  # sin el lanzamiento ni el resultado del segundo
    with pytest.raises(RuntimeError, match="has no launch in .*lost its tail.*ask Cayi"):
        runner.run(cfg)
    assert log.read_bytes() == kept  # no apunta nada
    # Borrado entero, el aviso es el de un registro perdido, no el de la cola.
    log.unlink()
    with pytest.raises(RuntimeError, match="registry was lost"):
        runner.run(cfg)


@pytest.mark.parametrize("tail", [b'{"v": 1, "event": "launch", "run', b"garbage\n"])
def test_nothing_is_appended_after_a_line_that_is_not_an_event(tmp_path: Path, tail: bytes) -> None:
    # Del coordinador (revisor de alarmas, ronda 2): un corte a mitad de escribir, o basura.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    runner.run(cfg)
    log = trials.location() / trials.LOG
    with open(log, "ab") as f:
        f.write(tail)
    kept = log.read_bytes()
    with pytest.raises(RuntimeError, match="is not an event .cut while writing"):
        trials.append({"event": "x"})
    with pytest.raises(RuntimeError, match="is not an event"):
        runner.run(cfg)  # el `launch`, antes de simular
    assert log.read_bytes() == kept


def test_nothing_is_appended_after_a_whole_last_line_without_its_line_break(tmp_path: Path) -> None:
    # Revisor del corrector del paso 4, m-2 (su sonda P6): un corte justo antes del salto de
    # línea, o una reparación a mano que se lo come; el evento nuevo se le pegaría detrás.
    trials.append({"event": "one"}, tmp_path)
    trials.append({"event": "two"}, tmp_path)
    log = tmp_path / trials.LOG
    log.write_bytes(log.read_bytes().removesuffix(b"\n"))
    kept = log.read_bytes()
    with pytest.raises(RuntimeError, match="does not end with a line break .cut while writing"):
        trials.append({"event": "three"}, tmp_path)
    assert log.read_bytes() == kept
    with open(log, "ab") as f:  # la reparación de docs/backtest.md: `echo >> trials/trials.jsonl`
        f.write(b"\n")
    trials.append({"event": "three"}, tmp_path)
    read = trials.read(tmp_path)
    assert not read.problems and [e["event"] for e in read.events] == ["one", "two", "three"]


@pytest.mark.parametrize("fails", [False, True])
def test_a_run_whose_result_cannot_be_recorded_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    # Otro proceso muere a mitad de escribir mientras este simula: el `result` (o el
    # `record_failure`) no se apunta, y el run sale con el error, no en silencio.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    log = trials.location() / trials.LOG
    simulate = runner.simulate

    def cut_meanwhile(
        prepared: runner.Prepared, run_id: str, started: pd.Timestamp
    ) -> runner.Result:
        with open(log, "ab") as f:
            f.write(b'{"v": 1, "event": "laun')
        if fails:
            raise ValueError("the simulation failed")
        return simulate(prepared, run_id, started)

    monkeypatch.setattr(runner, "simulate", cut_meanwhile)
    with pytest.raises(RuntimeError, match="is not an event") as said:
        runner.run(cfg)
    assert isinstance(said.value.__context__, ValueError) is fails
    assert log.read_bytes().endswith(b'{"v": 1, "event": "laun')
    # Reparada a mano, el run queda lanzado sin resultado: cuenta como en curso al congelar.
    log.write_bytes(log.read_bytes().removesuffix(b'{"v": 1, "event": "laun'))
    registry = trials.read()
    assert not registry.problems and [e["event"] for e in registry.events] == ["launch"]


def test_returns_saved_after_reading_the_registry_are_not_orphans(tmp_path: Path) -> None:
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    registry = trials.read()
    # Otro proceso lanza un run y guarda sus rentabilidades entre la lectura y la comprobación.
    trials.record_launch(cfg, "r1")
    trials.write_returns("r1", pd.Series([0.0], index=pd.DatetimeIndex([T0], name="date")))
    assert trials.orphan_returns(registry, trials.location()) is None
    assert trials.orphan_returns(trials.Registry(returns={"r1"}), trials.location())


def test_a_run_cut_after_its_returns_does_not_look_truncated(tmp_path: Path) -> None:
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    trials.record_launch(cfg, "r1")
    daily = pd.Series([0.0], index=pd.DatetimeIndex([T0], name="date"))
    trials.write_returns("r1", daily)  # y se corta antes de apuntar el resultado
    runner.run(cfg)
    assert [e["status"] for e in events("result")] == ["ok"]


def test_a_failure_after_preparing_records_its_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Una estrategia de módulo propio, para que su hash se tome al lanzarla (sin él, no hay
    # trial_key), y un fallo al acabar de simular.
    cfg = own_hold(tmp_path, monkeypatch, "hold_failing_in_simulation")

    def broken(*_: object) -> None:
        raise RuntimeError("costs do not add up")

    monkeypatch.setattr(runner, "check_cost_totals", broken)
    with pytest.raises(RuntimeError):
        runner.run(cfg)
    (result,) = events("result")
    assert result["phase"] == "simulate" and result["trial_key"] is not None
    # Y los días que corrió (Err-w1): los que fijó el runner, con una config que no pedía ninguno.
    assert cfg.data.start is None and cfg.data.end is None
    assert result["window"] == {
        "start": "2026-01-01T01:00:00+00:00",
        "end": "2026-01-04T01:00:00+00:00",
    }
    assert trials.unrepeated_failures(trials.read()) == {"test": [result["run_id"]]}


def test_a_failure_counts_until_repeated_with_a_result() -> None:
    def launch(run_id: str, family: str = "f") -> dict:
        return {"event": "launch", "run_id": run_id, "family": family, "catalog_path": "/data"}

    def result(run_id: str, status: str, key: str | None, phase: str | None = None) -> dict:
        event = {"event": "result", "run_id": run_id, "status": status, "trial_key": key}
        return event | ({"phase": phase} if phase else {})

    registry = trials.Registry(
        events=[
            launch("prep"), result("prep", "error", None, "prepare"),  # config o datos: no
            launch("sim"), result("sim", "error", "k", "simulate"),
            launch("old"), result("old", "error", None),  # sin fase: de simulación, y sin clave
            launch("aborted"), result("aborted", "aborted", "k2", "simulate"),
            launch("other", "g"), result("other", "error", "k3", "save"),
        ]
    )  # fmt: skip
    assert trials.unrepeated_failures(registry) == {"f": ["sim", "old"], "g": ["other"]}
    # Uno anterior con la misma clave no la repite, ni uno posterior de otra familia (M se cuenta
    # por familia); repetida con resultado en la suya, aunque sea liquidada, deja de contar.
    registry.events[2:2] = [launch("before", "g"), result("before", "ok", "k3")]
    registry.events += [launch("elsewhere", "h"), result("elsewhere", "ok", "k")]
    assert trials.unrepeated_failures(registry) == {"f": ["sim", "old"], "g": ["other"]}
    registry.events += [launch("again"), result("again", "liquidated", "k")]
    assert trials.unrepeated_failures(registry) == {"f": ["old"], "g": ["other"]}


def request(
    run_id: str,
    family: str = "f",
    asked: str = "c",
    end: str | None = "2026-02",
    start: str | None = "2026-01",
) -> dict:
    """Un lanzamiento con su config pedida (`requested_sha256`, de `asked` y la ventana pedida).

    Su `config` no es una de verdad (`config.from_dict` no la lee), así que se compara por ese
    hash, como antes de Err-w1; `asked_for` da una de verdad.
    """
    data = {"start": start, "end": end}
    return {"event": "launch", "run_id": run_id, "family": family, "catalog_path": "/data",
            "requested_sha256": f"{asked}-{start}-{end}", "config": {"data": data}}  # fmt: skip


def outcome(
    run_id: str,
    status: str,
    key: str | None = None,
    phase: str | None = None,
    error: str = "",
    window: tuple[str, str] | None = None,
) -> dict:
    """Un resultado; sin `phase` o sin `window`, como los de antes de apuntarlas."""
    event = {"event": "result", "run_id": run_id, "status": status, "trial_key": key}
    ran = {"window": {"start": window[0], "end": window[1]}} if window else {}
    return event | ({"phase": phase} if phase else {}) | ({"error": error} if error else {}) | ran


def asked_for(
    run_id: str, start: str | None = None, end: str | None = None, **changes: dict
) -> dict:
    """Un lanzamiento con una config de verdad: la de BASE con otra ventana pedida y `changes`."""
    cfg = config.from_dict(BASE | {"data": BASE["data"] | {"start": start, "end": end}} | changes)
    return {"event": "launch", "run_id": run_id, "family": cfg.family, "catalog_path": "/data",
            "requested_sha256": trials.requested_sha256(cfg.to_dict()),
            "config": cfg.to_dict()}  # fmt: skip


def unrepeated(*events: dict) -> dict[str, list[str]]:
    """Los fallos sin repetir de un registro con esos eventos."""
    return trials.unrepeated_failures(trials.Registry(events=list(events)))


# Los fallos de estos tests no traen su ventana (`window`), como los de antes de apuntarla: siguen
# con la regla de entonces, la misma config pedida entera y con `start` y `end` pedidos. Los que
# la traen, más abajo (Err-w1).


def test_the_same_requested_config_with_a_result_repeats_a_failure() -> None:
    # Un bug de la estrategia: al arreglarla cambia su trial_key, pero la config pedida es la misma.
    failed = [request("bug"), outcome("bug", "error", "k-old-code", "simulate")]
    fixed = [request("fixed"), outcome("fixed", "ok", "k-new-code")]
    assert trials.unrepeated_failures(trials.Registry(events=failed + fixed)) == {}
    # En otra familia no sube el listón de esta.
    elsewhere = [request("fixed", "g"), outcome("fixed", "ok", "k-new-code")]
    assert trials.unrepeated_failures(trials.Registry(events=failed + elsewhere)) == {"f": ["bug"]}
    # Otra config pedida no lo repite, ni uno de antes del fallo.
    other = [request("other", asked="c2"), outcome("other", "ok", "k2")]
    assert trials.unrepeated_failures(trials.Registry(events=failed + other)) == {"f": ["bug"]}
    assert trials.unrepeated_failures(trials.Registry(events=fixed + failed)) == {"f": ["bug"]}


def test_a_second_result_of_the_same_run_does_not_repeat_its_failure() -> None:
    # Un run apunta un solo resultado; si apareciera otro, no sería un relanzamiento.
    failed = [request("bug"), outcome("bug", "error", "k", "simulate")]
    for second in [outcome("bug", "ok", "k"), outcome("bug", "ok", "k2")]:
        registry = trials.Registry(events=[*failed, second])
        assert trials.unrepeated_failures(registry) == {"f": ["bug"]}


def test_a_requested_config_without_end_does_not_repeat_a_failure() -> None:
    # Sin `end` ni la ventana apuntada, no se sabe qué días corrió cada lanzamiento: no vale.
    failed = [request("bug", end=None), outcome("bug", "error", "k1", "simulate")]
    later = [request("later", end=None), outcome("later", "ok", "k2")]
    assert trials.unrepeated_failures(trials.Registry(events=failed + later)) == {"f": ["bug"]}


def test_a_requested_config_without_start_does_not_repeat_a_failure() -> None:
    # Sin `start`, la ventana empieza donde empiece el catálogo al lanzar: tampoco vale.
    failed = [request("bug", start=None), outcome("bug", "error", "k1", "simulate")]
    later = [request("later", start=None), outcome("later", "ok", "k2")]
    assert trials.unrepeated_failures(trials.Registry(events=failed + later)) == {"f": ["bug"]}


def test_launches_without_requested_hash_do_not_repeat_a_failure() -> None:
    # Dos lanzamientos sin `requested_sha256` no piden "la misma config": no hay con qué comparar.
    failed = [request("bug"), outcome("bug", "error", "k1", "simulate")]
    later = [request("later"), outcome("later", "ok", "k2")]
    for launch in (failed[0], later[0]):
        del launch["requested_sha256"]
    assert trials.unrepeated_failures(trials.Registry(events=failed + later)) == {"f": ["bug"]}


def test_an_old_failure_that_fails_again_while_preparing_was_of_preparation() -> None:
    text = "ValueError: 5 bars without execution bars inside"
    old = [request("old"), outcome("old", "error", error=text)]  # sin fase ni trial_key
    same = [request("again"), outcome("again", "error", None, "prepare", text)]
    assert trials.unrepeated_failures(trials.Registry(events=old + same)) == {}
    # Con otro texto puede ser otra causa de hoy (sin catálogo, datos movidos): no lo prueba.
    other = [request("again"), outcome("again", "error", None, "prepare", "ValueError: no bars")]
    assert trials.unrepeated_failures(trials.Registry(events=old + other)) == {"f": ["old"]}
    # Volver a fallar al simular con el mismo texto prueba lo contrario: pasó de preparar.
    sim = [request("again"), outcome("again", "error", "k", "simulate", text)]
    assert trials.unrepeated_failures(trials.Registry(events=old + sim)) == {"f": ["old", "again"]}
    # Ni en otra familia, ni con una config sin `end`.
    away = [request("again", "g"), outcome("again", "error", None, "prepare", text)]
    assert trials.unrepeated_failures(trials.Registry(events=old + away)) == {"f": ["old"]}
    open_old = [request("old", end=None), outcome("old", "error", error=text)]
    open_same = [request("again", end=None), outcome("again", "error", None, "prepare", text)]
    registry = trials.Registry(events=open_old + open_same)
    assert trials.unrepeated_failures(registry) == {"f": ["old"]}


def test_an_old_failure_is_not_cleared_by_an_abort_while_preparing() -> None:
    # Un Ctrl-C al preparar, aunque traiga el mismo texto, no prueba que el original fuera de ahí.
    text = "KeyboardInterrupt: "
    old = [request("old"), outcome("old", "error", error=text)]
    aborted = [request("again"), outcome("again", "aborted", None, "prepare", text)]
    assert trials.unrepeated_failures(trials.Registry(events=old + aborted)) == {"f": ["old"]}


def test_an_old_failure_without_text_is_not_cleared_by_another_without_text() -> None:
    # Sin texto en ninguno de los dos no hay nada que comparar: no es "el mismo error".
    old = [request("old"), outcome("old", "error")]
    again = [request("again"), outcome("again", "error", None, "prepare")]
    assert "error" not in old[1] and "error" not in again[1]
    assert trials.unrepeated_failures(trials.Registry(events=old + again)) == {"f": ["old"]}
    empty = [old[0], old[1] | {"error": ""}, again[0], again[1] | {"error": ""}]
    assert trials.unrepeated_failures(trials.Registry(events=empty)) == {"f": ["old"]}


def test_a_failure_with_its_phase_is_not_cleared_by_failing_while_preparing() -> None:
    # Ya pasó de preparar: que hoy falle ahí (con el mismo texto, incluso) no dice nada de él.
    text = "ValueError: something"
    for phase, key in [("simulate", "k"), ("simulate", None), ("record", None)]:
        failed = [request("sim"), outcome("sim", "error", key, phase, text)]
        same = [request("again"), outcome("again", "error", None, "prepare", text)]
        registry = trials.Registry(events=failed + same)
        assert trials.unrepeated_failures(registry) == {"f": ["sim"]}, phase


WINDOW = ("2026-01-01T01:00:00+00:00", "2026-01-04T01:00:00+00:00")
GROWN = ("2026-01-01T01:00:00+00:00", "2026-01-05T01:00:00+00:00")


def test_the_same_config_on_the_same_real_window_repeats_a_failure() -> None:
    # Err-w1 (c con c2): con la ventana real apuntada se compara esa, y no `start` ni `end` pedidos.
    failed = [asked_for("bug"), outcome("bug", "error", "k1", "simulate", window=WINDOW)]
    # Config abierta y catálogo quieto: corre los mismos días. El código arreglado da otra clave.
    assert unrepeated(*failed, asked_for("fix"), outcome("fix", "ok", "k2", window=WINDOW)) == {}
    # El catálogo creció: la misma config abierta corre más días, y es otra prueba.
    grown = [asked_for("fix"), outcome("fix", "ok", "k2", window=GROWN)]
    assert unrepeated(*failed, *grown) == {"f": ["bug"]}
    # Pidiéndole los días del fallo vuelve a ser la misma, aunque lo pedido ya no coincida.
    fix = asked_for("fix", *WINDOW)
    assert fix["requested_sha256"] != failed[0]["requested_sha256"]
    assert unrepeated(*failed, fix, outcome("fix", "liquidated", "k2", window=WINDOW)) == {}
    # Otra config (un parámetro de la estrategia) sobre los mismos días no lo repite.
    other = asked_for("fix", strategy={"path": "m:C", "params": {"fast": 11, "slow": 30}})
    assert unrepeated(*failed, other, outcome("fix", "ok", "k2", window=WINDOW)) == {"f": ["bug"]}
    # Ni un resultado sin su ventana apuntada (de un checkout anterior): no hay con qué comparar.
    assert unrepeated(*failed, asked_for("fix"), outcome("fix", "ok", "k2")) == {"f": ["bug"]}


OPEN = BASE["data"] | {"start": None, "end": None}


@pytest.mark.parametrize(
    "changes",
    [
        {"venue": {"slippage_bps": 0.0}},
        {"data": OPEN | {"execution_bar": "1h"}},
        {"data": OPEN | {"max_unwatched_share": 0.5}},
        {"name": "b"},
    ],
    ids=["no slippage", "another execution bar", "more unwatched", "another name"],
)
def test_other_assumptions_or_another_name_on_the_same_days_do_not_repeat_a_failure(
    changes: dict,
) -> None:
    # Por la vía de la config pedida se compara todo menos `start`, `end` y el texto del
    # catálogo, supuestos del simulador incluidos: si no, un fallo con comisiones quedaría
    # repetido por un run sin ellas (la sonda q1 del revisor de Err-x).
    failed = [asked_for("bug"), outcome("bug", "error", "k1", "simulate", window=WINDOW)]
    other = asked_for("fix", **changes)
    assert other["requested_sha256"] != failed[0]["requested_sha256"]
    assert unrepeated(*failed, other, outcome("fix", "ok", "k2", window=WINDOW)) == {"f": ["bug"]}
    # Por la vía de la trial_key sí lo repite: ni los supuestos ni el nombre entran en ella, y
    # de los supuestos ya se ocupa `freeze` (Err-w3 = c).
    assert unrepeated(*failed, other, outcome("fix", "ok", "k1", window=WINDOW)) == {}


def test_other_hyperliquid_rules_on_the_same_days_do_repeat_a_failure() -> None:
    # Las reglas no se piden: son las del día de cada lanzamiento (tanda B del punto 4). Un fallo
    # de antes de una fila nueva se repite después; también con unas más baratas escritas a
    # mano, que de ese resultado ya se ocupa `freeze` (Fam-1 = b).
    failed = [asked_for("bug"), outcome("bug", "error", "k1", "simulate", window=WINDOW)]
    other = asked_for("fix", rules={"taker_fee": 0.0})
    assert other["config"]["rules"] != failed[0]["config"]["rules"]
    assert other["requested_sha256"] == failed[0]["requested_sha256"]
    assert unrepeated(*failed, other, outcome("fix", "ok", "k2", window=WINDOW)) == {}


def test_a_window_that_differs_only_in_its_start_does_not_repeat_a_failure() -> None:
    # Los mismos días son los dos extremos de la ventana, no solo el último (la sonda q2).
    failed = [asked_for("bug"), outcome("bug", "error", "k1", "simulate", window=WINDOW)]
    earlier = ("2025-12-31T01:00:00+00:00", WINDOW[1])
    later = [asked_for("fix"), outcome("fix", "ok", "k2", window=earlier)]
    assert unrepeated(*failed, *later) == {"f": ["bug"]}


def test_a_requested_window_beyond_the_catalog_is_another_window_when_it_grows() -> None:
    # La sonda p1 del revisor de Err-x: `start` y `end` pedidos, pero el catálogo no llegaba al
    # `end`. Al crecer, la misma config pedida corre más días: antes de Err-w1, desbloqueaba.
    asks = ("2026-01-01", "2026-01-11")
    failed = [asked_for("bug", *asks), outcome("bug", "error", "k1", "simulate", window=WINDOW)]
    grown = [asked_for("again", *asks), outcome("again", "ok", "k2", window=GROWN)]
    assert failed[0]["requested_sha256"] == grown[0]["requested_sha256"]
    assert unrepeated(*failed, *grown) == {"f": ["bug"]}
    same = [asked_for("again", *asks), outcome("again", "ok", "k2", window=WINDOW)]
    assert unrepeated(*failed, *same) == {}


def test_a_failure_without_its_window_keeps_the_requested_one() -> None:
    # Sin su ventana apuntada (los de antes de Err-w1) no hay días que comparar: sigue valiendo
    # la config pedida entera, con sus `start` y `end`.
    asks = ("2026-01-01", "2026-02-01")
    failed = [asked_for("bug", *asks), outcome("bug", "error", "k1", "simulate")]
    ok = outcome("fix", "ok", "k2", window=WINDOW)
    assert unrepeated(*failed, asked_for("fix", *asks), ok) == {}
    assert unrepeated(*failed, asked_for("fix", "2026-03-01", "2026-04-01"), ok) == {"f": ["bug"]}


def test_a_config_field_added_later_does_not_orphan_a_failure() -> None:
    # Mejora Continua, run 30: el `launch` del fallo es de antes de un campo de config.py y el
    # relanzamiento ya lo trae, así que su `requested_sha256` es otro. La config es la misma.
    old = asked_for("bug", *WINDOW)
    del old["config"]["account"]["isolated_margin"]
    old["requested_sha256"] = trials.digest(old["config"])
    fix, ok = asked_for("fix", *WINDOW), outcome("fix", "ok", "k2", window=WINDOW)
    assert old["requested_sha256"] != fix["requested_sha256"]
    failed = outcome("bug", "error", "k1", "simulate", window=WINDOW)
    assert unrepeated(old, failed, fix, ok) == {}
    # También con un fallo sin ventana apuntada, que sigue con la regla de antes.
    assert unrepeated(old, outcome("bug", "error", "k1", "simulate"), fix, ok) == {}
    # Y con uno de antes de apuntar la fase que vuelve a fallar al preparar igual: es el caso de
    # 559e, cuyo `launch` es anterior a `venue.market_buffer_bps`.
    text = "ValueError: 5 bars without execution bars inside"
    same = outcome("fix", "error", None, "prepare", text)
    assert unrepeated(old, outcome("bug", "error", error=text), fix, same) == {}
    # Con otro valor en ese campo no es la misma config.
    other = asked_for("fix", *WINDOW, account={"isolated_margin": 50.0})
    assert unrepeated(old, failed, other, ok) == {"f": ["bug"]}


def test_a_config_that_no_longer_loads_is_compared_by_its_recorded_hash() -> None:
    # Si `config.from_dict` ya no la lee (una clave que dejó de existir), vale la comparación de
    # antes: el `requested_sha256` que apuntó cada lanzamiento.
    old, fix = asked_for("bug", *WINDOW), asked_for("fix", *WINDOW)
    old["config"]["data"]["gone"] = 1
    failed = outcome("bug", "error", "k1", "simulate", window=WINDOW)
    ok = outcome("fix", "ok", "k2", window=WINDOW)
    assert unrepeated(old, failed, fix, ok) == {}
    assert unrepeated(old, failed, fix | {"requested_sha256": "other"}, ok) == {"f": ["bug"]}


def test_what_a_config_tries_leaves_out_the_code_the_name_and_the_assumptions() -> None:
    # Lo que `freeze.elsewhere` compara con los lanzamientos de las demos (I-1 del revisor del
    # paso del registro): la config pedida, sin el hash del código ni lo que no es de la prueba.
    base = config.from_dict(BASE).to_dict()
    tried = trials.tried(base)

    def changed(section: str | None = None, **values: object) -> str:
        if section is None:
            return trials.tried(base | values)
        return trials.tried(base | {section: base[section] | values})

    # No cuentan el nombre, la familia, los supuestos ni el catálogo.
    assert changed(name="b", family="g") == tried
    assert changed("venue", slippage_bps=0.0) == tried
    assert changed("rules", taker_fee=0.0) == tried
    assert changed("data", catalog="/other", execution_bar="1h") == tried
    # Ni cómo se escribe: un campo que el lanzamiento no traía, 3 y 3.0, o el mismo instante.
    assert trials.tried(BASE) == tried
    assert changed("strategy", params={"fast": 10.0, "slow": 30}) == tried
    assert changed("data", start="2024-01-01T00:00:00+00:00", end="2025-01-01 01:00+01:00") == tried
    # Sí lo que decide la prueba.
    different = [
        changed("strategy", params={"fast": 11, "slow": 30}),
        changed("strategy", path="m:D"),
        changed("data", instrument="Y"),
        changed("data", bar="1h"),
        changed("data", start="2024-01-02"),
        changed("data", end=None),
        changed("account", leverage=2.0),
    ]
    assert tried not in different and len(set(different)) == len(different)
    # Una config que ya no se lee con `from_dict` se compara con lo que traiga y sin la cuenta
    # (m-5 del revisor-b): la de entonces puede no tener los campos de la de hoy.
    bare = trials.tried(base, account=False)
    other_account = base | {"account": base["account"] | {"leverage": 2.0}}
    assert trials.tried(other_account, account=False) == bare
    assert bare not in (tried, trials.tried(other_account))
    for section in ("data", "account"):
        gone = base | {section: base[section] | {"gone": 1}}
        with pytest.raises(TypeError, match="gone"):
            config.from_dict(gone)
        assert trials.tried(gone) == bare
    assert trials.tried(gone | {"strategy": {"path": "m:D", "params": {}}}) != tried


def fixed_window(cfg: config.RunConfig) -> config.RunConfig:
    """Fija `start` y `end` de una config, cuatro días: pasa del catálogo de `own_hold`, de tres."""
    end = T0 + pd.Timedelta(days=4)
    data = dataclasses.replace(cfg.data, start=T0.isoformat(), end=end.isoformat())
    return dataclasses.replace(cfg, data=data)


BUG = '        raise RuntimeError("bug")\n'


def fails_with_a_bug(cfg: config.RunConfig, module: Path) -> dict:
    """Lanza `cfg` con un bug metido en su estrategia (la de `own_hold`) y devuelve el fallo."""
    first = "        iid = self.config.instrument_id\n"
    module.write_text(module.read_text().replace(first, BUG + first))
    with pytest.raises(RuntimeError, match="bug"):
        runner.run(cfg)
    failed = events("result")[-1]
    assert (failed["status"], failed["phase"]) == ("error", "simulate")
    return failed


def fixed_in_a_new_process(module: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Quita el bug y olvida el módulo ya cargado, como en un proceso nuevo."""
    module.write_text(module.read_text().replace(BUG, ""))
    monkeypatch.delitem(sys.modules, module.stem)
    monkeypatch.delitem(trials.LOADED_STRATEGIES, module.stem)


def test_a_strategy_bug_fixed_and_run_again_unblocks_its_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = fixed_window(own_hold(tmp_path, monkeypatch, "hold_with_a_bug"))
    failed = fails_with_a_bug(cfg, tmp_path / "hold_with_a_bug.py")
    assert trials.unrepeated_failures(trials.read()) == {"test": [failed["run_id"]]}
    fixed_in_a_new_process(tmp_path / "hold_with_a_bug.py", monkeypatch)
    runner.run(cfg)
    fixed = events("result")[1]
    assert fixed["status"] == "ok" and fixed["trial_key"] != failed["trial_key"]
    assert fixed["window"] == failed["window"]  # los mismos días: el catálogo no se ha movido
    assert trials.unrepeated_failures(trials.read()) == {}


def test_an_open_config_is_repeated_while_the_catalog_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # La sonda p1c del revisor de Err-x: sin `start` ni `end`, antes de Err-w1 un bug de la
    # estrategia bloqueaba su familia para siempre, aunque se relanzara sobre los mismos datos.
    cfg = own_hold(tmp_path, monkeypatch, "hold_open_with_a_bug")
    assert cfg.data.start is None and cfg.data.end is None
    failed = fails_with_a_bug(cfg, tmp_path / "hold_open_with_a_bug.py")
    fixed_in_a_new_process(tmp_path / "hold_open_with_a_bug.py", monkeypatch)
    runner.run(cfg)
    fixed = events("result")[1]
    assert fixed["trial_key"] != failed["trial_key"] and fixed["window"] == failed["window"]
    assert trials.unrepeated_failures(trials.read()) == {}


def costs_do_not_add_up(*_: object) -> None:
    """Sustituye a `runner.check_cost_totals`: un fallo del simulador al acabar de simular."""
    raise RuntimeError("costs do not add up")


@pytest.mark.parametrize("days", [None, 10])
def test_a_grown_catalog_is_another_window_until_the_days_of_the_failure_are_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, days: int | None
) -> None:
    # Las sondas p1 (`start` y `end` pedidos, más allá del catálogo) y c2 (config abierta), con el
    # ejemplo de Mejora Continua: falla por un bug y, cuando se arregla, el catálogo ya ha crecido
    # (el de Hyperliquid crece cada día): la misma config pedida corre un día más.
    name = f"hold_on_a_catalog_that_grows_{days}"
    cfg = own_hold(tmp_path, monkeypatch, name)
    if days:
        end = (T0 + pd.Timedelta(days=days)).isoformat()
        cfg = dataclasses.replace(
            cfg, data=dataclasses.replace(cfg.data, start=T0.isoformat(), end=end)
        )
    failed = fails_with_a_bug(cfg, tmp_path / f"{name}.py")
    fixed_in_a_new_process(tmp_path / f"{name}.py", monkeypatch)
    shutil.rmtree(tmp_path / "catalog")
    make_catalog(tmp_path / "catalog", [10_000.0, 10_100.0] * 36 + [5_000.0] * 24)
    runner.run(cfg)
    grown = events("result")[1]
    assert grown["status"] == "ok" and grown["window"]["start"] == failed["window"]["start"]
    assert (failed["window"]["end"], grown["window"]["end"]) == (
        "2026-01-04T01:00:00+00:00",
        "2026-01-05T01:00:00+00:00",
    )
    assert trials.unrepeated_failures(trials.read()) == {"test": [failed["run_id"]]}
    # Pidiéndole los días que dice el fallo corre los mismos, y desbloquea: ni lo pedido ni el
    # código (ni la trial_key) son ya los del fallo.
    ran = dataclasses.replace(cfg.data, **failed["window"])
    runner.run(dataclasses.replace(cfg, data=ran))
    again = events("result")[2]
    assert again["window"] == failed["window"] and again["trial_key"] != failed["trial_key"]
    assert trials.unrepeated_failures(trials.read()) == {}


def test_a_grid_whose_earlier_days_were_reingested_is_repeated_on_the_same_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Mejora Continua, run 30. El rango de un grid sale de los días previos a `start`: si se
    # reingieren, sus parámetros resueltos y su trial_key cambian con el mismo código, pero la
    # config pedida y los días que corre son los mismos. Exigiendo "la misma prueba salvo el
    # código" (Err-w1-a) se quedaba bloqueado para siempre.
    grid = Path(runner.__file__).parents[1] / "strategies" / "grid_neutral.py"
    (tmp_path / "grid_reingested.py").write_text(grid.read_text())  # como `own_hold`
    monkeypatch.syspath_prepend(str(tmp_path))
    inside = [10_050.0, 10_020.0] * 24
    cfg = run_config(make_catalog(tmp_path / "catalog", [10_000.0, 10_100.0] * 24 + inside), 1, 1)
    start = T0 + pd.Timedelta(days=2)
    end = start + pd.Timedelta(days=2)
    cfg = dataclasses.replace(
        cfg,
        data=dataclasses.replace(cfg.data, start=start.isoformat(), end=end.isoformat()),
        strategy=config.Strategy("grid_reingested:GridNeutral", {"levels": 5, "range_days": 2}),
    )
    with monkeypatch.context() as m:
        m.setattr(runner, "check_cost_totals", costs_do_not_add_up)
        with pytest.raises(RuntimeError):
            runner.run(cfg)
    (failed,) = events("result")
    assert failed["phase"] == "simulate" and failed["trial_key"] is not None
    shutil.rmtree(tmp_path / "catalog")
    make_catalog(tmp_path / "catalog", [9_900.0, 10_200.0] * 24 + inside)
    result = runner.run(cfg)
    assert (result.config.strategy.params["lower"], result.config.strategy.params["upper"]) == (
        9_900.0,
        10_200.0,
    )
    again = events("result")[1]
    assert again["status"] in trials.COUNTED and again["trial_key"] != failed["trial_key"]
    assert again["window"] == failed["window"]
    launches = events("launch")
    assert launches[0]["strategy_sha256"] == launches[1]["strategy_sha256"]
    assert trials.unrepeated_failures(trials.read()) == {}


def test_a_strategy_imported_before_its_hash_is_repeated_in_a_new_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = fixed_window(own_hold(tmp_path, monkeypatch, "hold_imported_early"))
    importlib.import_module("hold_imported_early")  # otro código la importó antes
    runner.run(cfg)
    (failed,) = events("result")
    assert (failed["status"], failed["phase"], failed["trial_key"]) == ("error", "record", None)
    assert trials.unrepeated_failures(trials.read()) == {"test": [failed["run_id"]]}
    monkeypatch.delitem(sys.modules, "hold_imported_early")  # un proceso nuevo
    runner.run(cfg)
    assert events("result")[1]["status"] == "ok"
    assert trials.unrepeated_failures(trials.read()) == {}


def test_an_old_failure_repeated_while_preparing_matches_the_real_message(tmp_path: Path) -> None:
    # El texto que compara es el que apunta runner.run: tipo y mensaje de la excepción.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    no_bars = dataclasses.replace(cfg.data, start="2027-01-01", end="2027-02-01")
    cfg = dataclasses.replace(cfg, data=no_bars)
    with pytest.raises(ValueError) as caught:
        runner.prepare(cfg)
    trials.record_launch(cfg, "old")
    error = f"{type(caught.value).__name__}: {caught.value}"
    trials.append({"event": "result", "run_id": "old", "status": "error", "error": error})
    assert trials.unrepeated_failures(trials.read()) == {"test": ["old"]}
    with pytest.raises(ValueError):
        runner.run(cfg)
    assert events("result")[1]["phase"] == "prepare"
    assert trials.unrepeated_failures(trials.read()) == {}


SAME_ERROR = "ValueError: 5 bars without execution bars inside"


@pytest.mark.parametrize(
    "failed, later",
    [
        (outcome("bug", "error", "k", "simulate"), outcome("again", "ok", "k")),
        (
            outcome("bug", "error", "k1", "simulate", window=WINDOW),
            outcome("again", "ok", "k2", window=WINDOW),
        ),
        (
            outcome("bug", "error", error=SAME_ERROR),
            outcome("again", "error", None, "prepare", SAME_ERROR),
        ),
    ],
    ids=["the same trial_key", "the same config on the same days", "the same error preparing"],
)
def test_the_catalog_of_the_repeat_is_checked_on_every_route(failed: dict, later: dict) -> None:
    # Err-w2, "a con salida": el resultado que repite vale si corrió sobre el catálogo del fallo
    # o sobre el de verdad. Se mira antes que nada, así que cubre las tres vías.
    def left(failed_on: str, again_on: str) -> dict[str, list[str]]:
        first = asked_for("bug", *WINDOW) | {"catalog_path": failed_on}
        again = asked_for("again", *WINDOW) | {"catalog_path": again_on}
        registry = trials.Registry(events=[first, failed, again, later])
        return trials.unrepeated_failures(registry, Path("/real"))

    # Un fallo sobre los datos de verdad, "repetido" con un catálogo de juguete: no vale.
    assert left("/real", "/toy") == {"f": ["bug"]}
    # Uno sobre un catálogo de juguete, relanzado sobre los de verdad: ese resultado entra en M
    # con datos reales.
    assert left("/toy", "/real") == {}
    # Los dos sobre el mismo, sea el de verdad o el del fallo.
    assert left("/real", "/real") == {}
    assert left("/toy", "/toy") == {}
    assert left("/toy", "/other") == {"f": ["bug"]}


def test_a_launch_without_its_catalog_does_not_repeat_a_failure() -> None:
    # Sin `catalog_path` en el posterior no se sabe sobre qué datos corrió: no repite, tampoco si
    # al del fallo le falta. Si solo le falta al del fallo, vale el de verdad.
    failed = outcome("bug", "error", "k", "simulate")
    first, again = asked_for("bug"), asked_for("again")
    unknown = {k: v for k, v in again.items() if k != "catalog_path"}
    assert unrepeated(first, failed, again, outcome("again", "ok", "k")) == {}
    assert unrepeated(first, failed, unknown, outcome("again", "ok", "k")) == {"f": ["bug"]}
    lost = {k: v for k, v in first.items() if k != "catalog_path"}
    assert unrepeated(lost, failed, unknown, outcome("again", "ok", "k")) == {"f": ["bug"]}
    registry = trials.Registry(events=[lost, failed, again, outcome("again", "ok", "k")])
    assert trials.unrepeated_failures(registry, Path("/data")) == {}
    assert trials.unrepeated_failures(registry, Path("/real")) == {"f": ["bug"]}


def test_the_text_of_the_catalog_is_not_part_of_the_requested_config() -> None:
    # La salida de Err-w2 por la vía de la config (la sonda q10 del revisor de Err-x): un fallo
    # sobre un catálogo de juguete con su ruta absoluta en el TOML, relanzado sobre el de verdad,
    # trae otro texto en `data.catalog`. El catálogo ya se compara por `catalog_path`.
    def launched(run_id: str, catalog: str, path: str, *asks: str) -> dict:
        launch = asked_for(run_id, *asks)
        launch["config"]["data"]["catalog"] = catalog
        return launch | {"catalog_path": path, "requested_sha256": trials.digest(launch["config"])}

    def left(*events: dict) -> dict[str, list[str]]:
        registry = trials.Registry(events=list(events))
        return trials.unrepeated_failures(registry, Path("/real/data/catalog"))

    toy = launched("bug", "/toy/catalog", "/toy/catalog")
    real = launched("fix", "data/catalog", "/real/data/catalog")
    assert toy["requested_sha256"] != real["requested_sha256"]
    failed = outcome("bug", "error", "k1", "simulate", window=WINDOW)
    ok = outcome("fix", "ok", "k2", window=WINDOW)
    assert left(toy, failed, real, ok) == {}
    # Relanzado sobre otro de juguete, no: ni es el del fallo ni el de verdad.
    other = launched("fix", "/other/catalog", "/other/catalog")
    assert left(toy, failed, other, ok) == {"f": ["bug"]}
    # Tampoco cuenta el texto en un fallo sin su ventana apuntada (la config pedida entera)...
    asks = ("2026-01-01", "2026-02-01")
    toy = launched("bug", "/toy/catalog", "/toy/catalog", *asks)
    real = launched("fix", "data/catalog", "/real/data/catalog", *asks)
    assert left(toy, outcome("bug", "error", "k1", "simulate"), real, ok) == {}
    # ... ni en uno de antes de apuntar la fase que vuelve a fallar al preparar igual.
    same = outcome("fix", "error", None, "prepare", SAME_ERROR)
    assert left(toy, outcome("bug", "error", error=SAME_ERROR), real, same) == {}
    other = launched("fix", "/other/catalog", "/other/catalog", *asks)
    assert left(toy, outcome("bug", "error", error=SAME_ERROR), other, same) == {"f": ["bug"]}


def test_a_result_on_a_toy_catalog_does_not_repeat_a_failure_on_the_real_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # La sonda p2 del revisor de Err-x. `data.catalog` es un texto relativo: la misma config
    # pedida, lanzada desde otro directorio, lee otros datos. La trial_key no lleva el catálogo,
    # así que antes de Err-w2 hasta "la misma prueba" lo daba por repetido.
    cfg = fixed_window(own_hold(tmp_path, monkeypatch, "hold_on_two_catalogs"))
    cfg = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, catalog="cat"))
    real, toy = (tmp_path / "real").resolve(), (tmp_path / "toy").resolve()
    make_catalog(real / "cat", [10_000.0, 10_100.0] * 36)
    make_catalog(toy / "cat", [10_000.0] * 72)  # las mismas fechas, otros precios
    monkeypatch.chdir(real)
    with monkeypatch.context() as m:
        m.setattr(runner, "check_cost_totals", costs_do_not_add_up)
        with pytest.raises(RuntimeError):
            runner.run(cfg)
    monkeypatch.chdir(toy)
    runner.run(cfg)
    (failed, again), launches = events("result"), events("launch")
    assert again["status"] == "ok" and again["trial_key"] == failed["trial_key"]
    assert again["window"] == failed["window"]
    assert launches[0]["requested_sha256"] == launches[1]["requested_sha256"]
    assert [e["catalog_path"] for e in launches] == [str(real / "cat"), str(toy / "cat")]
    blocked = {"test": [failed["run_id"]]}
    assert trials.unrepeated_failures(trials.read(), real / "cat") == blocked
    # Sin decir cuál es el de verdad, es el del worktree principal: tampoco es ninguno de estos.
    assert trials.unrepeated_failures(trials.read()) == blocked
    # Al revés vale: si el de verdad es el del resultado, ese entra en M con datos reales.
    assert trials.unrepeated_failures(trials.read(), toy / "cat") == {}


def test_the_real_catalog_is_the_one_freeze_requires(tmp_path: Path) -> None:
    # `data/catalog` del worktree principal, resuelto: en un worktree, `data` es un enlace a él.
    main = store.main_worktree(store.REPO)
    assert trials.real_catalog() == str((main / config.Data.catalog).resolve())
    repo = tmp_path / "repo"
    (repo / "elsewhere").mkdir(parents=True)
    (repo / "data").symlink_to(repo / "elsewhere")
    assert trials.real_catalog(repo) == str((repo / "elsewhere" / "catalog").resolve())


def test_the_simulator_hash_takes_only_the_runtime_dependencies_of_uv_lock(tmp_path: Path) -> None:
    lock = Path(trials.__file__).resolve().parents[3] / "uv.lock"
    found = trials.runtime_lock(lock)
    # Las 18 de `uv export --frozen --no-default-groups` (comprobado a mano en la ronda 16): si
    # cambia el conjunto, que sea a la vista.
    assert [line.split("==")[0] for line in found] == [
        "click", "colorama", "fsspec", "msgspec", "narwhals", "nautilus-trader", "numpy",
        "packaging", "pandas", "plotly", "portion", "pyarrow", "python-dateutil", "pytz",
        "sortedcontainers", "tqdm", "tzdata", "uvloop",
    ]  # fmt: skip
    assert all(line.count("==") == 1 for line in found)
    assert found[0].endswith(" @ registry=https://pypi.org/simple")
    # Subir una del panel o de desarrollo no cambia la huella; una de ejecución, sí.
    text = lock.read_text()
    copy = tmp_path / "uv.lock"

    def bumped(name: str) -> str:
        old = next(p for p in tomllib.loads(text)["package"] if p["name"] == name)
        copy.write_text(
            text.replace(f'name = "{name}"\nversion = "{old["version"]}"',
                         f'name = "{name}"\nversion = "999"')
        )  # fmt: skip
        return trials.file_sha256(copy)

    same = trials.file_sha256(lock)
    assert bumped("starlette") == same and bumped("ruff") == same
    assert bumped("pandas") != same
    # La misma versión de otro origen (un fork, git) es otro código.
    pandas = next(p for p in tomllib.loads(text)["package"] if p["name"] == "pandas")
    copy.write_text(
        text.replace(f'name = "pandas"\nversion = "{pandas["version"]}"\nsource = {{ registry',
                     f'name = "pandas"\nversion = "{pandas["version"]}"\nsource = {{ git')
    )  # fmt: skip
    assert trials.file_sha256(copy) != same


def test_a_lock_without_exactly_one_editable_project_says_so(tmp_path: Path) -> None:
    lock = Path(trials.__file__).resolve().parents[3] / "uv.lock"
    copy = tmp_path / "uv.lock"
    copy.write_text(
        lock.read_text().replace('source = { editable = "." }', 'source = { virtual = "." }')
    )
    with pytest.raises(ValueError, match=r"expected exactly one editable project, found \[\]"):
        trials.runtime_lock(copy)
