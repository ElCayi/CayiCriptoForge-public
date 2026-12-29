"""Las alarmas: su config, sus hashes, el aviso, la repetición y las dos alarmas de ejemplo.

Las velas son de juguete, escritas aquí: ningún test lee el catálogo.
"""

import ast
import dataclasses
import importlib
import inspect
import itertools
import json
import math
import os
import pkgutil
import random
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from nautilus_trader.common.actor import Actor
from nautilus_trader.model.data import Bar
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from nautilus_trader.trading.strategy import Strategy

import cayiforge.alarms
from cayiforge import indicators
from cayiforge.alarms import config, replay
from cayiforge.alarms.alert import FIELDS, Alert, alert_id
from cayiforge.alarms.base import LIVE_CLOSED_BARS, Alarm
from cayiforge.alarms.config import AlarmSpec
from cayiforge.alarms.price import PriceLevel
from cayiforge.backtest.simulator import is_simulator
from cayiforge.data.bars import INTERVALS, bar_type

ROOT = Path(__file__).resolve().parents[1]
INSTRUMENT = "BTC-USD-PERP.HYPERLIQUID"
MINUTE_NS = 60_000_000_000
MINUTE_MS = 60_000

Row = tuple[float, float, float, float]  # open, high, low, close


def toy_bars(rows: list[Row], minutes: list[int] | None = None, bar: str = "1m") -> list[Bar]:
    """Construye velas de juguete fechadas al cierre: la i-ésima cierra en el minuto `minutes[i]`.

    Por defecto, minutos 1, 2, 3…; saltarse uno es un hueco.
    """
    minutes = minutes or list(range(1, len(rows) + 1))
    btype = bar_type(INSTRUMENT, INTERVALS[bar])
    step = INTERVALS[bar].delta.value // MINUTE_NS
    return [
        Bar(
            btype,
            *(Price(x, 1) for x in row),
            Quantity(1, 5),
            m * step * MINUTE_NS,
            m * step * MINUTE_NS,
        )
        for row, m in zip(rows, minutes, strict=True)
    ]


def closes_bars(closes: list[float], minutes: list[int] | None = None) -> list[Bar]:
    """Construye velas de juguete con solo el cierre (apertura, máximo y mínimo iguales a él)."""
    return toy_bars([(c, c, c, c) for c in closes], minutes)


def spec(path: str, params: dict[str, Any], trigger: str | None = None, **top: object) -> AlarmSpec:
    """Construye una alarma validada como si viniera de su TOML."""
    alarm: dict[str, Any] = {"path": path, "params": params}
    if trigger is not None:
        alarm["trigger"] = trigger
    raw = {"name": "toy", "data": {"instrument": INSTRUMENT, "bar": "1m"}, "alarm": alarm, **top}
    return config.from_dict(raw)


def price(trigger: str | None = None, **params: object) -> AlarmSpec:
    """Construye un `PriceLevel` a 100k con `params`."""
    return spec("cayiforge.alarms.price:PriceLevel", {"level": 100000.0, **params}, trigger)


def percent_b(trigger: str | None = None, **params: object) -> AlarmSpec:
    """Construye un `PercentB` con `params`."""
    return spec("cayiforge.alarms.bollinger:PercentB", params, trigger)


def minute(alert: Alert) -> int:
    """Devuelve el minuto en que cierra la vela del aviso, como en `toy_bars`."""
    return alert.bar_close // MINUTE_MS


def fired(alarm: AlarmSpec, bars: list[Bar]) -> list[tuple[int, str]]:
    """Repite `alarm` y devuelve (minuto de cierre, regla) de cada aviso."""
    return [(minute(a), a.rule) for a in replay.replay([alarm], bars)]


# --- Fuera del hash del simulador, y sin Strategy ------------------------------------------------


def test_no_backtest_or_strategy_loads_the_alarms_or_the_indicators() -> None:
    # indicators.py y alarms/ están fuera del hash del simulador (simulator.SIMULATOR) porque
    # ningún backtest los carga. Si eso cambia, un cambio en ellos movería resultados sin mover
    # ningún hash.
    code = (
        "import importlib, pkgutil, sys\n"
        "import cayiforge.backtest.runner, cayiforge.backtest.sweep, cayiforge.strategies as s\n"
        "for m in pkgutil.iter_modules(s.__path__):\n"
        "    importlib.import_module(f'{s.__name__}.{m.name}')\n"
        "print(' '.join(sys.modules))"
    )
    loaded = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            check=True).stdout.split()  # fmt: skip
    leaked = sorted(
        m for m in loaded if m == "cayiforge.indicators" or m.startswith("cayiforge.alarms")
    )
    assert not leaked, (
        f"a backtest or strategy now loads {leaked}: if a strategy uses them, remove "
        "'!src/cayiforge/indicators.py' and/or '!src/cayiforge/alarms/' from SIMULATOR in "
        "src/cayiforge/backtest/simulator.py so they enter the simulator hash"
    )
    assert not is_simulator("src/cayiforge/indicators.py")
    assert not is_simulator("src/cayiforge/alarms/base.py")


FORBIDDEN = ("cayiforge.indicators", "cayiforge.alarms")  # fuera del hash del simulador


def imported(tree: ast.Module, module: str) -> set[str]:
    """Devuelve los módulos que importa el código de `module`, a cualquier profundidad.

    También los de dentro de una función, y los relativos (`from .. import x`) resueltos; de
    `from a import b`, tanto `a` como `a.b` (`b` puede ser un módulo).
    """
    package = module.rsplit(".", 1)[0]
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".")
                parent = ".".join(parts[: len(parts) - node.level + 1])
                base = f"{parent}.{base}" if base else parent
            names.add(base)
            names.update(f"{base}.{alias.name}" for alias in node.names)
    return names


def leaks(path: Path, module: str) -> list[str]:
    """Dice qué importa `path` (el módulo `module`) de `FORBIDDEN`."""
    names = imported(ast.parse(path.read_text()), module)
    return sorted(n for n in names if any(n == f or n.startswith(f + ".") for f in FORBIDDEN))


def test_no_strategy_or_simulator_module_imports_the_alarms_or_the_indicators() -> None:
    # Estático, para lo que el de arriba no ve: un import dentro de una función o en un
    # subpaquete de las estrategias. Lee cada archivo; no importa nada.
    src = ROOT / "src"
    files = [
        p for p in sorted(src.rglob("*.py"))
        if p.is_relative_to(src / "cayiforge/strategies")
        or is_simulator(p.relative_to(ROOT).as_posix())
    ]  # fmt: skip
    assert any(p.is_relative_to(src / "cayiforge/strategies") for p in files)
    assert any(p.is_relative_to(src / "cayiforge/backtest") for p in files)
    found = {}
    for p in files:
        module = ".".join(p.relative_to(src).with_suffix("").parts)
        if bad := leaks(p, module):
            found[p.relative_to(ROOT).as_posix()] = bad
    assert not found, (
        f"{found}: if a strategy uses them, remove '!src/cayiforge/indicators.py' and/or "
        "'!src/cayiforge/alarms/' from SIMULATOR in src/cayiforge/backtest/simulator.py"
    )


@pytest.mark.parametrize(
    "source",
    [
        "def on_start():\n    from cayiforge import indicators\n",
        "import cayiforge.alarms.price as p\n",
        "from ...alarms import price\n",
        "from ... import indicators\n",
    ],
)
def test_the_static_guard_sees_imports_anywhere(tmp_path: Path, source: str) -> None:
    path = tmp_path / "probe.py"
    path.write_text(source)
    assert leaks(path, "cayiforge.strategies.fam.probe")


def alarm_modules() -> list[str]:
    """Lista los módulos de `cayiforge.alarms` (también de subpaquetes), con nombre completo."""
    package = cayiforge.alarms
    return [m.name for m in pkgutil.walk_packages(package.__path__, f"{package.__name__}.")]


def test_no_class_in_the_alarms_package_is_a_strategy() -> None:
    alarms: list[str] = []
    for name in alarm_modules():
        for _, cls in inspect.getmembers(importlib.import_module(name), inspect.isclass):
            if cls is Strategy:  # config.py la importa para negarla (`alarm_class`)
                continue
            assert not issubclass(cls, Strategy), f"{cls} inherits from Strategy"
            if issubclass(cls, Alarm):
                assert issubclass(cls, Actor)
                alarms.append(cls.__name__)
    assert {"PriceLevel", "PercentB"} <= set(alarms)


def test_every_module_is_engine_cli_lab_or_one_alarm() -> None:
    # Lo que decide dónde suena una alarma está en `alarm_sha256` (su módulo) o en
    # `engine_sha256` (ENGINE); __main__.py solo interpreta la línea de órdenes, lab.py solo
    # apunta las repeticiones del Lab, layout.py solo dice dónde está cada archivo del vivo,
    # live.py solo entrega lo que da `replay()` en vivo, parity.py solo compara uno con otro y
    # pulled.py solo comprueba la copia que lee parity.
    engine = {".".join(Path(f).with_suffix("").parts) for f in config.ENGINE}
    for name in alarm_modules():
        module = importlib.import_module(name)
        own = [
            c for _, c in inspect.getmembers(module, inspect.isclass)
            if issubclass(c, Alarm) and c.__module__ == name and c.RULES
        ]  # fmt: skip
        if name.endswith((".__main__", ".lab", ".layout", ".live", ".parity", ".pulled")):
            assert not own and name not in engine
        elif own:
            assert name not in engine, f"{name} defines an alarm: keep it out of ENGINE"
        else:
            assert name in engine, f"{name} is neither an alarm nor in config.ENGINE"
    assert "cayiforge.alarms.__init__" in engine and "cayiforge.indicators" in engine


def test_the_cli_does_not_decide_where_an_alarm_sounds() -> None:
    # __main__.py queda fuera de los dos hashes: solo puede llamar, no calcular.
    tree = ast.parse((ROOT / "src/cayiforge/alarms/__main__.py").read_text())
    defined = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.ClassDef)}
    assert defined <= {"main"}


# --- La config ------------------------------------------------------------------------------


def write(tmp_path: Path, name: str, body: str) -> Path:
    """Escribe el TOML `body` como `name`.toml en `tmp_path`."""
    path = tmp_path / f"{name}.toml"
    path.write_text(body)
    return path


TOML = """
name = "{name}"
[data]
instrument = "BTC-USD-PERP.HYPERLIQUID"
bar = "{bar}"
[alarm]
path = "{path}"
params = {{ level = 100000 }}
"""


def toml(name: str = "btc-100k", bar: str = "1m", path: str = "") -> str:
    """Devuelve el TOML de un `PriceLevel` con lo que se cambie."""
    return TOML.format(name=name, bar=bar, path=path or "cayiforge.alarms.price:PriceLevel")


def test_the_example_configs_load() -> None:
    for path in sorted((ROOT / "configs" / "alarms").glob("*.toml")):
        if path.name == "live.toml":  # las activas en vivo, no una alarma (test_alarms_live)
            continue
        loaded = config.load(path)
        assert loaded.name == path.stem
    assert config.load(ROOT / "configs/alarms/btc-100k.toml").params == {
        "level": 100000.0, "mode": "touch", "side": "both"
    }  # fmt: skip


@pytest.mark.parametrize(
    ("name", "body", "error"),
    [
        ("BTC", toml(name="BTC"), "slug"),
        ("x" * 41, toml(name="x" * 41), "slug"),
        ("other", toml(name="btc-100k"), "must match its file name"),
        ("btc-100k", toml(bar="2m"), "data.bar"),
        ("btc-100k", toml(path="cayiforge.strategies.hold:Hold"), "inside cayiforge.alarms"),
        ("btc-100k", toml(path="cayiforge.alarmsx.price:PriceLevel"), "inside cayiforge.alarms"),
        ("btc-100k", toml(path="cayiforge.alarms.sub.price:PriceLevel"), "no subpackages"),
        ("btc-100k", toml(path="cayiforge.alarms.:PriceLevel"), "no subpackages"),
        ("btc-100k", toml(path="cayiforge.alarms.base:Alarm"), "is not an alarm"),
        ("btc-100k", toml(path="cayiforge.alarms.price:MODES"), "is not an alarm"),
        ("btc-100k", toml() + 'trigger = "once"\n', "trigger"),
        ("btc-100k", toml() + "colour = 1\n", "unknown alarm keys: alarm.colour"),
        ("btc-100k", toml().replace("level = 100000", "level = -1"), "params.level"),
        ("btc-100k", toml().replace("level = 100000", "level = 1, x = 2"), "unknown params: x"),
    ],
)
def test_a_wrong_config_is_rejected(tmp_path: Path, name: str, body: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        config.load(write(tmp_path, name, body))


class StrategyAlarm(PriceLevel, Strategy):
    """Una alarma que además es una `Strategy`: tendría `submit_order`."""


def test_an_alarm_that_is_a_strategy_or_lives_elsewhere_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("cayiforge.alarms.price.Both", StrategyAlarm, raising=False)
    with pytest.raises(ValueError, match="is a Strategy"):
        config.alarm_class("cayiforge.alarms.price:Both")
    # Importada en otro módulo: su hash saldría del módulo equivocado.
    monkeypatch.setattr("cayiforge.alarms.bollinger.PriceLevel", PriceLevel, raising=False)
    with pytest.raises(ValueError, match="defined in cayiforge.alarms.price"):
        config.alarm_class("cayiforge.alarms.bollinger:PriceLevel")


def test_the_alarm_hash_uses_resolved_params_and_trigger_and_not_name_or_urgency() -> None:
    base = price()
    assert base.trigger == "cross"
    same = [
        price("cross", mode="touch", side="both"),
        spec("cayiforge.alarms.price:PriceLevel", {"level": 100000}, name="other", urgent=True),
    ]
    assert all(s.alarm_sha256 == base.alarm_sha256 for s in same)
    different = [
        price(mode="close"),
        price(side="above"),
        price("while", side="above"),
        spec("cayiforge.alarms.price:PriceLevel", {"level": 100001.0}),
    ]
    assert len({base.alarm_sha256, *(s.alarm_sha256 for s in different)}) == len(different) + 1
    assert percent_b().params == {"length": 20, "mult": 2.0}
    assert percent_b().alarm_sha256 == percent_b(length=20, mult=2).alarm_sha256


class OtherLevel(PriceLevel):
    """Otra clase de alarma en el módulo de `PriceLevel`, con su mismo código y parámetros."""


def test_the_alarm_hash_includes_the_class(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(OtherLevel, "__module__", "cayiforge.alarms.price")
    monkeypatch.setattr("cayiforge.alarms.price.OtherLevel", OtherLevel, raising=False)
    other = spec("cayiforge.alarms.price:OtherLevel", {"level": 100000.0})
    assert other.params == price().params and other.alarm_sha256 != price().alarm_sha256


def test_a_hand_made_spec_is_resolved_and_frozen() -> None:
    # Sin pasar por `from_dict`: los mismos parámetros resueltos, el mismo hash y el mismo
    # calentamiento que la alarma de su TOML.
    hand = AlarmSpec("toy", INSTRUMENT, "1m", "cayiforge.alarms.price:PriceLevel", {"level": 1e5})
    assert hand == price() and hand.alarm_sha256 == price().alarm_sha256 and hand.warmup == 3
    with pytest.raises(TypeError):
        hand.params["level"] = 5.0  # pyright: ignore[reportIndexIssue]  # inmutable, a propósito
    assert replay.replay([hand], closes_bars([99000.0, 99000.0, 100500.0]))[0].alarm_sha256 == (
        hand.alarm_sha256
    )
    with pytest.raises(ValueError, match="instrument id"):
        AlarmSpec("toy", "btc", "1m", "cayiforge.alarms.price:PriceLevel", {"level": 1e5})


@pytest.mark.parametrize("bad", [math.nan, math.inf, [1], None, {"a": 1}])
def test_resolved_params_are_plain_finite_values(
    monkeypatch: pytest.MonkeyPatch, bad: object
) -> None:
    monkeypatch.setattr(PriceLevel, "resolve_params", classmethod(lambda cls, p, t: {"x": bad}))
    with pytest.raises(ValueError, match="a str, a bool, an int or a finite float"):
        price()


def test_the_rules_an_alarm_can_give_follow_its_params(monkeypatch: pytest.MonkeyPatch) -> None:
    assert price().rules == ("touch_up", "touch_down")
    assert price(mode="close", side="below").rules == ("close_down",)
    assert price(mode="failed_break", side="above").rules == ("failed_break_up",)
    assert price("while", side="below").rules == ("close_below",)
    assert percent_b().rules == ("above_upper", "below_lower")  # por defecto, todas sus RULES
    # Una alarma no apunta una regla que sus params no dan: `rules_for` no puede mentir.
    monkeypatch.setattr(PriceLevel, "rules_for", classmethod(lambda cls, p, t: ("touch_down",)))
    with pytest.raises(ValueError, match="gave 'touch_up', which its params cannot give"):
        replay.replay([price()], closes_bars([99000.0, 99000.0, 100500.0]))
    for wrong in [(), ("nope",), ("touch_up", "touch_up"), ["touch_up"]]:
        monkeypatch.setattr(PriceLevel, "rules_for", classmethod(lambda cls, p, t, w=wrong: w))
        with pytest.raises(ValueError, match="rules_for gave"):
            price()


def test_no_alarm_needs_more_bars_than_the_live_alarm_sees(monkeypatch: pytest.MonkeyPatch) -> None:
    assert percent_b("while", length=LIVE_CLOSED_BARS).warmup == LIVE_CLOSED_BARS
    with pytest.raises(ValueError, match="from 1 to 4999"):
        percent_b("while", length=LIVE_CLOSED_BARS + 1)
    # Con "cross", el %B necesita también el de la vela anterior: el vivo evalúa la última de
    # las que ve, así que una menos.
    assert percent_b(length=LIVE_CLOSED_BARS - 1).lead == LIVE_CLOSED_BARS - 1
    with pytest.raises(ValueError, match="needs 4999 bars before .* to 4998"):
        percent_b(length=LIVE_CLOSED_BARS)
    assert (price().lead, price("while", side="above").lead) == (2, 0)
    monkeypatch.setattr(PriceLevel, "lead_for", classmethod(lambda cls, p, t: 1))
    with pytest.raises(ValueError, match=r"needs 1 bars before .* from 2 \(warmup_for - 1\)"):
        price()
    monkeypatch.setattr(PriceLevel, "warmup_for", classmethod(lambda cls, p, t: 0))
    with pytest.raises(ValueError, match="needs 0 bars"):
        price()


def test_the_hashes_are_of_the_loaded_code_and_a_change_on_disk_fails_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Como `trials.code_changed`: un aviso nunca sale firmado con el hash de un código que no lo
    # calculó. Simula que alguien edita los módulos en disco con el proceso vivo.
    alarm, bars = price(), closes_bars([99000.0, 99000.0, 100500.0])
    signed = replay.replay([alarm], bars)[0]
    monkeypatch.setattr(config, "code_sha256", lambda path: "0" * 64)
    assert alarm.alarm_sha256 == signed.alarm_sha256 == price().alarm_sha256  # sin leer el disco
    with pytest.raises(RuntimeError, match="code changed during the run: engine, .*price"):
        replay.replay([alarm], bars)


def test_a_hash_never_takes_nan() -> None:
    # Un NaN daría un JSON que no es JSON: `digest` lo rechaza aunque nadie se lo pase hoy.
    assert config.digest({"x": 3.0}) == config.digest({"x": 3})
    for bad in (math.nan, math.inf):
        with pytest.raises(ValueError, match="not JSON compliant"):
            config.digest({"x": bad})


def fresh_import(monkeypatch: pytest.MonkeyPatch, module: str) -> dict[str, bool]:
    """Prepara `module` para importarse de nuevo, sin su hash, y apunta cuándo se lee del disco.

    Devuelve un dict que dirá, la primera vez que se calcule su hash, si ya estaba importado. Al
    acabar el test, todo vuelve a ser como antes (el módulo, su atributo en el paquete y los
    hashes cargados).
    """
    package, _, name = module.rpartition(".")
    monkeypatch.setattr(sys.modules[package], name, sys.modules[module])
    monkeypatch.delitem(sys.modules, module)
    monkeypatch.setattr(config, "LOADED_ALARMS", {})
    seen: dict[str, bool] = {}
    real = config.code_sha256
    target = config.module_file(module)

    def spy(path: Path) -> str:
        if path == target:
            seen.setdefault("imported", module in sys.modules)
        return real(path)

    monkeypatch.setattr(config, "code_sha256", spy)
    return seen


def test_the_alarm_hash_is_taken_before_importing_its_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `alarm_class` lee el disco antes de importar: lo que se firma es lo que se carga.
    seen = fresh_import(monkeypatch, "cayiforge.alarms.price")
    config.alarm_class("cayiforge.alarms.price:PriceLevel")
    assert seen == {"imported": False}


def test_an_alarm_imported_by_other_code_takes_its_hash_on_definition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Si otro código importa el módulo antes, `Alarm.__init_subclass__` lo toma al definir la
    # clase, con el módulo recién leído, y no más tarde, cuando el disco pudo cambiar.
    seen = fresh_import(monkeypatch, "cayiforge.alarms.price")
    importlib.import_module("cayiforge.alarms.price")
    assert seen == {"imported": True} and "cayiforge.alarms.price" in config.LOADED_ALARMS


def test_the_engine_hash_covers_its_modules_and_not_the_alarms(tmp_path: Path) -> None:
    src = tmp_path / "src"
    for name in config.ENGINE:
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        (src / name).write_text((config.SRC / name).read_text())
    assert config.engine_sha256(src) == config.engine_sha256()
    base = src / "cayiforge/alarms/base.py"
    base.write_text(base.read_text().replace('"""', '"""Docstring. ', 1))  # sin código nuevo
    assert config.engine_sha256(src) == config.engine_sha256()
    base.write_text(base.read_text() + "\nX = 1\n")
    assert config.engine_sha256(src) != config.engine_sha256()
    assert "cayiforge/data/bars.py" in config.ENGINE  # decide la hora de cada vela


# --- El aviso ---------------------------------------------------------------------------------


def toy_alert(**changes: object) -> Alert:
    """Construye un aviso fijo, con lo que se cambie."""
    fields: dict[str, Any] = {
        "alarm": "btc-100k",
        "alarm_sha256": "a" * 64,
        "engine_sha256": "b" * 64,
        "rule": "touch_up",
        "instrument": INSTRUMENT,
        "bar": "1m",
        "bar_close": 1_765_324_860_000,
        "close": 100012.5,
        "values": {"level": 100000.0, "prev_close": 99950.0, "high": 100020.0},
    }
    fields.update(changes)
    return Alert(**fields)


def test_the_id_of_a_known_alert_does_not_change() -> None:
    # Fijado a mano: sha256("1|" + "a" * 64 + "|touch_up|1765324860000")[:16]. Cambiarlo rompe
    # la comparación del Lab con el vivo y con todo lo ya apuntado.
    assert toy_alert().id == "f6a9d220d011a9c1"
    assert alert_id("a" * 64, "touch_up", 1_765_324_860_000) == "f6a9d220d011a9c1"


def test_the_id_depends_only_on_alarm_hash_rule_and_bar() -> None:
    base = toy_alert().id
    for change in [
        {"values": {"level": 1.0}},
        {"close": 1.0},
        {"alarm": "renamed"},
        {"urgent": True},
        {"detected_at": 1_765_324_861_234},
        {"engine_sha256": "c" * 64},
    ]:
        assert toy_alert(**change).id == base, change
    for change in [
        {"alarm_sha256": "c" * 64},
        {"rule": "touch_down"},
        {"bar_close": 1_765_324_920_000},
    ]:
        assert toy_alert(**change).id != base, change


def test_an_alert_is_canonical_json_and_reads_back() -> None:
    alert = toy_alert(values={"pct_b": math.nan, "upper": math.inf, "lower": 1})
    line = alert.to_json()
    assert " " not in line
    assert list(json.loads(line)) == sorted(FIELDS)
    assert json.loads(line)["values"] == {"lower": 1.0, "pct_b": None, "upper": None}
    assert Alert.from_json(line) == alert
    assert Alert.from_json(line).to_json() == line
    with pytest.raises(TypeError):
        alert.values["lower"] = 2.0  # pyright: ignore[reportIndexIssue]  # inmutable, a propósito


@pytest.mark.parametrize(
    ("edit", "error"),
    [
        (lambda d: d | {"id": "0" * 16}, "does not match"),
        (lambda d: d | {"rule": "Touch Up"}, "rule"),
        (lambda d: d | {"bar_close": 1.5}, "bar_close"),
        (lambda d: d | {"v": 2}, "v"),
        (lambda d: {k: v for k, v in d.items() if k != "urgent"}, "exactly the fields"),
        (lambda d: d | {"text": "hola"}, "exactly the fields"),
        (lambda d: d | {"v": True}, "v"),
        (lambda d: d | {"v": 1.0}, "v"),
        (lambda d: d | {"kind": "missed"}, "kind"),
        (lambda d: d | {"alarm_sha256": int("1" * 64)}, "alarm_sha256"),
        (lambda d: d | {"engine_sha256": int("1" * 64)}, "engine_sha256"),
        (lambda d: d | {"instrument": 5}, "instrument"),
        (lambda d: d | {"instrument": None}, "instrument"),
        (lambda d: d | {"instrument": "btc"}, "instrument"),
        (lambda d: d | {"bar": "2m"}, "bar"),
        (lambda d: d | {"bar": [1]}, "bar"),
        (lambda d: d | {"detected_at": -1}, "detected_at"),
        (lambda d: d | {"values": {"the level": 1.0}}, "invalid alert value"),
        (lambda d: d | {"values": {"level": True}}, "invalid alert value"),
        (lambda d: d | {"values": {"level": math.nan}}, "no NaN"),
        (lambda d: d | {"close": math.inf}, "no Infinity"),
        (lambda d: d | {"bar_close": 2**53}, "bar_close"),  # JavaScript lo redondearía
        (lambda d: d | {"bar_close": 2**70}, "bar_close"),
        (lambda d: d | {"values": {}}, "at least one value"),
    ],
)
def test_a_wrong_alert_line_is_rejected(
    edit: Callable[[dict[str, object]], dict[str, object]], error: str
) -> None:
    data = json.loads(toy_alert().to_json())
    with pytest.raises(ValueError, match=error):
        Alert.from_json(json.dumps(edit(data), sort_keys=True, separators=(",", ":")))


@pytest.mark.parametrize(
    "edit",
    [
        lambda s: s.replace('"level":100000.0', '"level":1e999'),  # se leería como infinito
        lambda s: s.replace('"close":100012.5', '"close":5.0,"close":100012.5'),  # gana la última
        lambda s: s.replace('"urgent":false', '"urgent":false,"urgent":false'),
        lambda s: s.replace('"close":100012.5', '"close":100012.50'),
        lambda s: s.replace('"level":100000.0', '"level":100000'),  # un entero donde va un float
        lambda s: s.replace('"level":100000.0', '"level":1e5'),
        lambda s: s.replace(",", ", "),  # espacios
        lambda s: s + " ",
        lambda s: s + "\r\n",
        lambda s: s + "\n\n",
        lambda s: '{"v":1,' + s[1:].replace(',"v":1', ""),  # claves desordenadas
        lambda s: s.replace('"btc-100k"', '"btc-\\u0031\\u0030\\u0030k"'),  # escapes de más
    ],
)
def test_a_line_that_is_not_canonical_is_rejected(edit: Callable[[str], str]) -> None:
    # Una línea que se lee como un aviso válido, pero que al volver a escribirla sale otra.
    line = toy_alert().to_json()
    assert Alert.from_json(line + "\n") == Alert.from_json(line)  # el \n final se admite
    assert edit(line) != line
    with pytest.raises(ValueError, match="canonical"):
        Alert.from_json(edit(line))


def test_an_alarm_fits_in_a_set() -> None:
    # Por nombre, `alarm_sha256` y `urgent` (`params` no es hashable): dos iguales, un elemento.
    path = "cayiforge.alarms.price:PriceLevel"
    urgent = spec(path, {"level": 100000.0}, urgent=True)
    alarms = {price(), price(), urgent, price(level=1.0), price(mode="touch")}  # touch, el de antes
    assert len(alarms) == 3 and hash(price()) == hash(price(mode="touch"))


def test_an_alert_fits_in_a_set_by_its_id() -> None:
    alerts = {toy_alert(), toy_alert(), toy_alert(rule="touch_down")}
    assert len(alerts) == 2 and hash(toy_alert()) == hash(toy_alert().id)


# --- Sin claves -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        *replay.KEY_VARIABLES,
        "HL_PK",
        "HYPERLIQUID_PRIVATE_KEY",
        "HYPERLIQUID_AGENT_KEY",
        "CAYIFORGE_HYPERLIQUID_PK",
        "hyperliquid_secret",
        "BOT_HL_VAULT",
        "SSH_PRIVATE_KEY",
        "WALLET_MNEMONIC",
        "WALLET_SEED_PHRASE",
        # Pegadas o en plural: con HYPERLIQUID, en cualquier sitio; con HL, palabras enteras.
        "HYPERLIQUID_PRIVATEKEY",
        "HYPERLIQUID_KEYS",
        "HYPERLIQUID_API_SECRETS",
        "HYPERLIQUIDPK",
        "HL_PRIVATEKEY",
        "HL_SECRETKEY",
        "ETH_PRIVATEKEY",
    ],
)
def test_replay_refuses_to_start_with_a_key_in_the_environment(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "x")
    with pytest.raises(RuntimeError, match=name):
        replay.replay([price()], closes_bars([1.0, 2.0]))


@pytest.mark.parametrize(
    "name",
    [
        # Las semillas de números al azar no son la de una wallet.
        "PYTHONHASHSEED",
        "RANDOM_SEED",
        "NUMPY_SEED",
        "PL_GLOBAL_SEED",
        "WALLET_SEED",
        # Con HL, solo palabras enteras: la de un escritorio y las del grabador no son claves.
        "HL_INITIAL_WORKSPACE_TOKEN",
        "HL_RECORDER_HOST",
        "HL_RECORDER_HEALTHCHECK_URL",
        "HL_MARK_RECORDER_HEALTHCHECK_URL",
        "HL_KEYBOARD_LAYOUT",
        "HLPK",
        # Hyperliquid sin nada de clave, y una clave pública.
        "HYPERLIQUID_TESTNET",
        "HYPERLIQUID_NETWORK",
        "HYPERLIQUID_ACCOUNT_ADDRESS",
        "KITTY_PUBLIC_KEY",
        "PATH",
    ],
)
def test_only_names_that_look_like_keys_are_refused(name: str) -> None:
    # Solo nombres, y la CLI arranca con estas puestas.
    assert not replay.key_variable(name)
    replay.refuse_keys({name: "x"})


def test_replay_refuses_to_start_with_any_credential(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Lista blanca, vacía: el proceso de alarmas no lleva ninguna credencial (la de Telegram será
    # del repartidor, otro proceso), sea cual sea su nombre.
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    replay.refuse_keys()  # vacío, arranca
    for name in ["telegram-token", "hl-pk", "wallet.key"]:
        (tmp_path / name).write_text("x")
    with pytest.raises(RuntimeError, match="hl-pk, .*telegram-token, .*wallet.key"):
        replay.replay([price()], closes_bars([1.0, 2.0]))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path / "missing"))
    replay.refuse_keys()


# --- La repetición --------------------------------------------------------------------------


def test_replay_checks_its_alarms_and_bars() -> None:
    bars = closes_bars([1.0, 2.0])
    with pytest.raises(ValueError, match="no alarms"):
        replay.replay([], bars)
    with pytest.raises(ValueError, match="same name"):
        replay.replay([price(), percent_b()], bars)
    other = spec("cayiforge.alarms.price:PriceLevel", {"level": 1.0}, name="x")
    other = dataclasses.replace(other, bar="5m")
    with pytest.raises(ValueError, match="share instrument and bar"):
        replay.replay([price(), other], bars)
    with pytest.raises(ValueError, match="1-MINUTE"):
        replay.replay([price()], toy_bars([(1.0, 1.0, 1.0, 1.0)], bar="5m"))
    assert replay.replay([price()], []) == []


def test_replay_refuses_repeated_or_unordered_bars() -> None:
    # Tramos que se solapan repetirían velas: el "cierre anterior" sería la propia vela.
    bars = closes_bars([99000.0, 99500.0, 100500.0, 99000.0])
    for wrong in [bars + bars[2:], [bars[1], bars[0], *bars[2:]], [bars[0], bars[0]]]:
        with pytest.raises(ValueError, match="strictly forward"):
            replay.replay([price()], wrong)
    btype, b = bars[0].bar_type, bars[0]
    early = Bar(btype, b.open, b.high, b.low, b.close, b.volume, b.ts_event, b.ts_event - 1)
    with pytest.raises(ValueError, match="ts_event == ts_init"):
        replay.replay([price()], [early, *bars[1:]])


def test_several_alarms_share_one_engine_in_order() -> None:
    a = spec("cayiforge.alarms.price:PriceLevel", {"level": 100000.0}, name="a")
    b = spec("cayiforge.alarms.price:PriceLevel", {"level": 100000.0, "mode": "close"}, name="b")
    bars = closes_bars([99000.0, 99000.0, 100500.0, 99000.0])
    alerts = replay.replay([b, a], bars)
    assert [(x.alarm, x.rule, minute(x)) for x in alerts] == [
        ("b", "close_up", 3), ("a", "touch_up", 3), ("b", "close_down", 4), ("a", "touch_down", 4),
    ]  # fmt: skip
    assert alerts[0].engine_sha256 == config.engine_sha256()
    assert alerts[0].alarm_sha256 == b.alarm_sha256
    assert alerts[0].detected_at is None


def test_an_error_in_an_alarm_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    # Nautilus no se lo traga: un fallo en `evaluate` para la repetición, no la deja sin avisos.
    def boom(self: PriceLevel, window: object) -> None:
        raise ZeroDivisionError("boom")

    monkeypatch.setattr(PriceLevel, "evaluate", boom)
    with pytest.raises(ZeroDivisionError, match="boom"):
        replay.replay([price()], closes_bars([1.0, 2.0, 3.0]))


# --- PriceLevel -----------------------------------------------------------------------------


def test_a_touch_from_below_after_closing_below_sounds() -> None:
    # La 3 abre encima de 100k, cae y cierra debajo (es un `touch_down`, no un `touch_up`); la
    # siguiente sube y toca 100k: el retoque suena.
    above: Row = (100400, 100600, 100300, 100500)
    bars = toy_bars([above, above, (100500, 100600, 99000, 99500), (99500, 100000, 99400, 99800)])
    alerts = replay.replay([price()], bars)
    assert [(a.rule, minute(a)) for a in alerts] == [("touch_down", 3), ("touch_up", 4)]
    assert dict(alerts[1].values) == {"level": 100000.0, "prev_close": 99500.0, "high": 100000.0}
    assert alerts[1].close == 99800.0


def wick(high: float) -> Row:
    """Construye una vela que mete la mecha hasta `high` desde 99500 y vuelve a cerrar en 99500."""
    return (99500, high, 99400, 99500)


FAR: Row = (99500, 99600, 99400, 99500)  # debajo de 100k, sin tocarlo


def test_a_touch_does_not_repeat_while_the_price_hovers_at_the_level() -> None:
    # Cinco mechas seguidas hasta 100k, cerrando debajo: un solo aviso. Una vela que no toca
    # rearma la regla.
    assert fired(price(), toy_bars([FAR, FAR, *[wick(100100)] * 5])) == [(3, "touch_up")]
    rows = [FAR, FAR, wick(100000), FAR, wick(100050)]
    assert fired(price(), toy_bars(rows)) == [(3, "touch_up"), (5, "touch_up")]
    above: list[Row] = [(100500, 100600, 100400, 100500)] * 2
    down: list[Row] = [(100500, 100600, 99900, 100500)] * 4  # mechas hasta 99900 desde encima
    assert fired(price(), toy_bars([*above, *down])) == [(3, "touch_down")]


def test_close_up_and_close_down_never_need_the_previous_bar_check() -> None:
    # Tras un `close_up` la vela siguiente parte de encima: la regla no puede cumplirse dos velas
    # seguidas. Con "close", cada vela que cruza con su cierre suena, sin mirar la de antes.
    rng = random.Random(40)
    closes = [round(100000 + rng.uniform(-300, 300)) for _ in range(2000)] + [100000] * 3
    expected = [
        (i + 1, "close_up" if prev < 100000 else "close_down")
        for i, (prev, c) in enumerate(itertools.pairwise(closes), start=1)
        if i >= 2 and (prev < 100000 <= c or prev > 100000 >= c)
    ]
    assert len(expected) > 500
    assert fired(price(mode="close"), closes_bars([float(c) for c in closes])) == expected


ROWS: list[Row] = [
    (99000, 99100, 98900, 99000),  # 1: calentamiento
    (99000, 99200, 98900, 99100),  # 2: calentamiento, lejos del nivel
    (99100, 100100, 98900, 99500),  # 3: toca desde abajo y cierra debajo
    (99500, 100000, 99400, 99900),  # 4: vuelve a tocar desde abajo (justo el nivel)
    (99900, 100300, 99800, 100200),  # 5: cierra encima
    (100200, 100400, 100100, 100300),  # 6: sigue encima
    (100300, 100350, 99950, 100100),  # 7: toca desde arriba, cierra encima
    (100100, 100150, 99700, 99800),  # 8: cierra debajo
    (99800, 99900, 99600, 99700),  # 9: sigue debajo, sin tocar
    (99700, 100050, 99600, 99800),  # 10: vuelve a tocar desde abajo
]


@pytest.mark.parametrize(
    ("params", "trigger", "expected"),
    [
        ({}, None, [(3, "touch_up"), (7, "touch_down"), (10, "touch_up")]),
        ({"side": "above"}, None, [(3, "touch_up"), (10, "touch_up")]),
        ({"side": "below"}, None, [(7, "touch_down")]),
        ({"mode": "close"}, None, [(5, "close_up"), (8, "close_down")]),
        ({"mode": "close", "side": "above"}, "cross", [(5, "close_up")]),
        ({"mode": "close", "side": "below"}, "cross", [(8, "close_down")]),
        ({"side": "above"}, "while", [(5, "close_above"), (6, "close_above"), (7, "close_above")]),
        ({"side": "below"}, "while", [(1, "close_below"), (2, "close_below"), (3, "close_below"),
                                      (4, "close_below"), (8, "close_below"), (9, "close_below"),
                                      (10, "close_below")]),
    ],
)  # fmt: skip
def test_price_level_rules(
    params: dict[str, Any], trigger: str | None, expected: list[tuple[int, str]]
) -> None:
    # Con "cross", las dos primeras no se evalúan (calentamiento). 4 y 5 también tocan desde un
    # cierre debajo, pero la vela anterior ya tocaba: callan, y 9 (sin tocar) rearma la regla
    # para 10. Igual 8 tras 7 con `touch_down`. Con "while", en cada vela de su lado.
    assert fired(price(trigger, **params), toy_bars(ROWS)) == expected


def test_price_level_sounds_once_per_bar_even_at_the_level() -> None:
    bars = closes_bars([99000.0, 99000.0, 100000.0, 100000.0, 101000.0, 100000.0])
    assert fired(price(mode="close"), bars) == [(3, "close_up"), (6, "close_down")]
    assert fired(price("while", side="above"), bars) == [
        (3, "close_above"), (4, "close_above"), (5, "close_above"), (6, "close_above")
    ]  # fmt: skip


def test_price_level_across_a_gap_compares_with_the_last_bar_there_is() -> None:
    bars = closes_bars([99000.0, 99500.0, 100500.0], minutes=[1, 2, 30])
    assert fired(price(), bars) == [(30, "touch_up")]


@pytest.mark.parametrize(
    ("params", "trigger", "error"),
    [
        ({}, "while", "side is required"),
        ({"side": "both"}, "while", "params.side must be one of above, below"),
        ({"side": "above", "mode": "close"}, "while", "unknown params: mode"),
        ({"mode": "wick"}, None, "params.mode"),
        ({"side": "up"}, None, "params.side"),
        ({"level": True}, None, "params.level"),
        ({"level": math.nan}, None, "params.level"),
        ({"level": 10**400}, None, "params.level"),
    ],
)
def test_price_level_rejects_wrong_params(
    params: dict[str, Any], trigger: str | None, error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        price(trigger, **params)


# --- PriceLevel, el doble check (`mode = "failed_break"`) -------------------------------------

HIGH: Row = (100500, 100600, 100400, 100500)  # encima de 100k, sin tocarlo


def failed_breaks(
    rows: list[Row], lead: Row = FAR, minutes: list[int] | None = None, **params: object
) -> list[tuple[int, str, dict[str, float | None]]]:
    """Repite un `failed_break` a 100k sobre `rows`, tras su calentamiento de velas `lead`.

    Devuelve (minuto, regla, values) de cada aviso, con los minutos contados desde la primera de
    `rows` (la primera evaluada).
    """
    alarm = spec(
        "cayiforge.alarms.price:PriceLevel", {"level": 100000.0, "mode": "failed_break", **params}
    )
    warm = alarm.warmup - 1
    minutes = minutes or list(range(1, len(rows) + 1))
    bars = toy_bars([lead] * warm + rows, [*range(1, warm + 1), *(m + warm for m in minutes)])
    return [(minute(a) - warm, a.rule, dict(a.values)) for a in replay.replay([alarm], bars)]


def up(extreme: float, bars: int) -> dict[str, float | None]:
    """Devuelve los `values` de un `failed_break` a 100k con ese extremo y esas velas."""
    return {"level": 100000.0, "extreme": extreme, "bars": float(bars)}


def test_a_failed_break_can_go_and_come_back_in_the_same_bar() -> None:
    # La mecha pasa 100k y la vela cierra de vuelta debajo: suena en ella, con `bars` 0.
    assert failed_breaks([(99500, 100200, 99400, 99800)]) == [
        (1, "failed_break_up", up(100200, 0))
    ]  # fmt: skip
    assert failed_breaks([(100500, 100600, 99800, 100200)], lead=HIGH) == [
        (1, "failed_break_down", up(99800, 0))
    ]  # fmt: skip


def test_a_failed_break_comes_back_some_bars_later_and_keeps_the_extreme() -> None:
    rows: list[Row] = [
        (99500, 100300, 99400, 100100),  # 1: la ida, cierra encima
        (100100, 100500, 100050, 100400),  # 2: sigue encima (el extremo)
        (100400, 100450, 100000, 100000),  # 3: cierra justo en el nivel: aún no es la vuelta
        (100000, 100100, 99700, 99800),  # 4: la vuelta
    ]
    assert failed_breaks(rows) == [(4, "failed_break_up", up(100500, 3))]
    mirror: list[Row] = [(200000 - o, 200000 - lo, 200000 - h, 200000 - c) for o, h, lo, c in rows]
    assert failed_breaks(mirror, lead=HIGH) == [(4, "failed_break_down", up(99500, 3))]


def test_a_failed_break_comes_back_within_its_window_or_disarms_silently() -> None:
    # La ida cierra encima, cinco velas más cierran encima y la sexta vuelve: `bars` 6.
    rows: list[Row] = [(99500, 100300, 99400, 100100), *[HIGH] * 5, (100500, 100600, 99700, 99800)]
    assert failed_breaks(rows) == []
    assert failed_breaks(rows, within=6) == [(7, "failed_break_up", up(100600, 6))]
    # Con 0, solo la misma vela.
    assert failed_breaks([(99500, 100200, 99400, 99800)], within=0) == [
        (1, "failed_break_up", up(100200, 0))
    ]  # fmt: skip
    assert failed_breaks([(99500, 100300, 99400, 100100), (100100, 100100, 99700, 99800)],
                         within=0) == []  # fmt: skip


def test_reaching_the_level_exactly_does_not_arm_a_failed_break() -> None:
    assert failed_breaks([(99500, 100000, 99400, 99800)]) == []
    assert failed_breaks([(100500, 100600, 100000, 100200)], lead=HIGH) == []
    # Pero la ida sí puede partir de un cierre justo en el nivel: la vela siguiente lo pasa.
    assert failed_breaks([(99500, 100000, 99400, 100000), (100000, 100300, 99700, 99800)]) == [
        (2, "failed_break_up", up(100300, 0))
    ]  # fmt: skip


def test_a_failed_break_can_start_from_a_close_right_at_the_level() -> None:
    # El caso del revisor: la primera cierra justo en 100k (y en su máximo, sin pasarlo), la
    # segunda lo pasa y cierra 600 encima, y la tercera vuelve debajo. Es una ruptura fallida.
    rows: list[Row] = [
        (99500, 100000, 99400, 100000),  # 1: llega justo y cierra en el nivel: no arma
        (100000, 100800, 99900, 100600),  # 2: la ida, desde un cierre en el nivel
        (100600, 100700, 99000, 99200),  # 3: la vuelta
    ]
    assert failed_breaks(rows, side="above") == [(3, "failed_break_up", up(100800, 1))]
    # Y simétrico: la 2 también parte de un cierre en el nivel, mete la mecha debajo (99900) y
    # cierra encima, así que con `side = "both"` es además un `failed_break_down`.
    assert failed_breaks(rows) == [
        (2, "failed_break_down", up(99900, 0)), (3, "failed_break_up", up(100800, 1))
    ]  # fmt: skip
    mirror: list[Row] = [(200000 - o, 200000 - lo, 200000 - h, 200000 - c) for o, h, lo, c in rows]
    assert failed_breaks(mirror, lead=HIGH) == [
        (2, "failed_break_up", up(100100, 0)), (3, "failed_break_down", up(99200, 1))
    ]  # fmt: skip
    # Con varias idas en la excursión, la primera a tiempo: la 1 pasa y cierra en el nivel, la 2
    # lo vuelve a pasar, y la 3 vuelve. Con `within` 1, la 1 queda lejos y cuenta la 2.
    twice: list[Row] = [
        (99500, 100500, 99400, 100000),  # 1: la ida, cierra justo en el nivel
        (100000, 100300, 100000, 100100),  # 2: otra ida, desde el cierre en el nivel
        (100100, 100200, 99700, 99800),  # 3: la vuelta
    ]
    assert failed_breaks(twice) == [(3, "failed_break_up", up(100500, 2))]
    assert failed_breaks(twice, within=1) == [(3, "failed_break_up", up(100300, 1))]


ROUND_TRIP: list[Row] = [
    (99500, 100200, 99400, 99800),  # 1: pasa por encima y vuelve: failed_break_up
    (99800, 99900, 99700, 99800),  # 2: debajo
    (99800, 100300, 99700, 100200),  # 3: cruza y cierra encima (otra ida, sin vuelta)
    (100200, 100300, 99900, 100100),  # 4: pasa por debajo y vuelve: failed_break_down
]


@pytest.mark.parametrize(
    ("side", "expected"),
    [
        ("both", [(1, "failed_break_up"), (4, "failed_break_down")]),
        ("above", [(1, "failed_break_up")]),
        ("below", [(4, "failed_break_down")]),
    ],
)
def test_failed_break_sides(side: str, expected: list[tuple[int, str]]) -> None:
    assert [(m, rule) for m, rule, _ in failed_breaks(ROUND_TRIP, side=side)] == expected


def test_a_failed_break_counts_the_bars_there_are_across_a_gap() -> None:
    # Ida en el minuto 1 y vuelta en el 30, tras un hueco: es la vela siguiente, `bars` 1.
    rows: list[Row] = [(99500, 100300, 99400, 100100), (100100, 100200, 99700, 99800)]
    assert failed_breaks(rows, minutes=[1, 30]) == [(30, "failed_break_up", up(100300, 1))]


def test_a_failed_break_needs_a_new_trip_to_sound_again() -> None:
    back: Row = (99500, 100200, 99400, 99800)  # pasa por encima y cierra de vuelta
    assert [m for m, _, _ in failed_breaks([back, FAR, FAR, FAR, FAR])] == [1]
    assert [m for m, _, _ in failed_breaks([back, FAR, FAR, back])] == [1, 4]


def test_a_failed_break_does_not_repeat_while_the_price_hovers_at_the_level() -> None:
    # Como el toque: cinco mechas seguidas que pasan el nivel y vuelven son un aviso, y una vela
    # sin ruptura fallida lo rearma.
    back: Row = (99500, 100200, 99400, 99800)
    assert [m for m, _, _ in failed_breaks([back] * 5)] == [1]
    assert [m for m, _, _ in failed_breaks([back, FAR, back])] == [1, 3]
    down: Row = (100500, 100600, 99800, 100200)
    assert [m for m, _, _ in failed_breaks([down] * 5, lead=HIGH)] == [1]
    # Una ruptura fallida del otro lado no la calla: hacia abajo arma en 1, hacia arriba vuelve
    # en 2 y hacia abajo vuelve en 3.
    rows: list[Row] = [
        (100500, 100600, 99800, 99900),  # 1: ida hacia abajo, cierra debajo
        (99900, 100200, 99800, 99900),  # 2: pasa por encima y cierra debajo: failed_break_up
        (99900, 100300, 99800, 100100),  # 3: cierra encima: failed_break_down
    ]
    assert [(m, r) for m, r, _ in failed_breaks(rows, lead=HIGH)] == [
        (2, "failed_break_up"), (3, "failed_break_down")
    ]  # fmt: skip


def failed_breaks_by_hand(
    candles: list[Row], level: float, within: int
) -> list[tuple[int, str, float, int]]:
    """Calcula las rupturas fallidas con un autómata que recorre las velas, como en la definición.

    Apunta cada ida (parte de un cierre no del otro lado y pasa el nivel) hasta el siguiente
    cierre del lado de partida, que es la vuelta si alguna ida llega a tiempo: suena con la
    primera. Devuelve (índice de la vuelta, dirección, extremo, velas de la ida a la vuelta) de
    las que suenan: no la que sigue a otra vuelta del mismo lado en la vela anterior.
    """
    idas: dict[str, list[int]] = {"up": [], "down": []}  # las idas desde el último cierre en casa
    out: list[tuple[int, str, float, int]] = []
    for k in range(1, len(candles)):
        prev_close, (_, high, low, close) = candles[k - 1][3], candles[k]
        for d, goes, back in [
            ("up", prev_close <= level < high, close < level),
            ("down", prev_close >= level > low, close > level),
        ]:
            if goes:
                idas[d].append(k)
            if back:
                if in_time := [start for start in idas[d] if k - start <= within]:
                    span = candles[in_time[0] : k + 1]
                    extreme = max(c[1] for c in span) if d == "up" else min(c[2] for c in span)
                    out.append((k, d, extreme, k - in_time[0]))
                idas[d] = []
    backs = {(k, d) for k, d, _, _ in out}
    return [x for x in out if (x[0] - 1, x[1]) not in backs]


def random_rows(seed: int, tick: float, n: int, bounded: bool = True) -> list[Row]:
    """Construye `n` velas al azar desde 100k, con precios en `tick`.

    Con `bounded`, el cierre no sale de 99600 a 100400: se queda alrededor del nivel de las
    alarmas de precio, y con `tick` 50 muchas velas cierran o llegan justo a él. Pegado a un tope
    puede repetir cierre varias velas seguidas; sin `bounded`, el cierre camina libre.
    """
    rng = random.Random(seed)
    rows: list[Row] = []
    close = 100000.0
    low_bound, high_bound = (99600, 100400) if bounded else (-math.inf, math.inf)

    def tick_round(x: float) -> float:
        return round(round(x / tick) * tick, 1)

    for _ in range(n):
        step = close + rng.uniform(-80, 80)
        o, close = close, tick_round(min(max(step, low_bound), high_bound))
        high = tick_round(max(o, close) + rng.uniform(0, 90))
        low = tick_round(min(o, close) - rng.uniform(0, 90))
        rows.append((o, high, low, close))
    return rows


@pytest.mark.parametrize("tick", [0.1, 50.0])
@pytest.mark.parametrize("within", [0, 1, 5])
def test_failed_break_matches_the_definition_and_only_needs_its_warmup(
    within: int, tick: float
) -> None:
    # Sobre velas al azar alrededor de 100k, lo mismo que el autómata de la definición desde la
    # primera vela evaluable; y empezar más tarde (el vivo, con su calentamiento) no cambia nada.
    rows = random_rows(within, tick, 3000)
    alarm = price(mode="failed_break", within=within)
    first = alarm.warmup - 1  # índice de la primera vela evaluable
    expected = [
        (k + 1, f"failed_break_{d}", extreme, float(bars))
        for k, d, extreme, bars in failed_breaks_by_hand(rows, 100000.0, within)
        if k >= first
    ]
    alerts = replay.replay([alarm], toy_bars(rows))
    got = [(minute(a), a.rule, a.values["extreme"], a.values["bars"]) for a in alerts]
    assert len(expected) > 100 and got == expected
    later = replay.replay([alarm], toy_bars(rows[1000:], list(range(1001, 3001))))
    assert later == [a for a in alerts if minute(a) > 1000 + first]


def test_failed_break_params() -> None:
    alarm = price(mode="failed_break")
    assert alarm.params == {"level": 100000.0, "mode": "failed_break", "side": "both", "within": 5}
    assert alarm.alarm_sha256 == price(mode="failed_break", within=5).alarm_sha256
    assert alarm.alarm_sha256 != price(mode="failed_break", within=6).alarm_sha256
    assert price(mode="failed_break", within=4996).warmup == 4999


@pytest.mark.parametrize(
    ("params", "trigger", "error"),
    [
        ({"mode": "failed_break", "within": -1}, None, "within must be an integer from 0 to 4996"),
        ({"mode": "failed_break", "within": 4997}, None, "params.within"),
        ({"mode": "failed_break", "within": 2.0}, None, "params.within"),
        ({"mode": "failed_break", "within": True}, None, "params.within"),
        ({"within": 5}, None, "within only goes with mode = 'failed_break'"),
        ({"mode": "close", "within": 5}, None, "within only goes with"),
        ({"mode": "failed_break", "side": "above"}, "while", "unknown params: mode"),
        ({"side": "above", "within": 5}, "while", "unknown params: within"),
    ],
)
def test_failed_break_rejects_wrong_params(
    params: dict[str, Any], trigger: str | None, error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        price(trigger, **params)


# --- PercentB -------------------------------------------------------------------------------

# Planas en 100 y luego un salto arriba que dura, otro abajo y una vuelta.
JUMPS = [100.0, 101.0] * 3 + [110.0, 112.0, 113.0, 100.0, 80.0, 79.0, 100.0, 101.0]


def test_percent_b_waits_its_warmup_and_cross_needs_a_previous_value() -> None:
    alarm = percent_b(length=5, mult=1.0)
    pct = indicators.percent_b(JUMPS, 5, 1.0)
    assert pct[:4] == [None] * 4
    # %B > 1 en las velas 7, 8 y 9, y < 0 en 10, 11 y 12: con "cross" suena solo al empezar; con
    # "while", en cada una.
    assert fired(alarm, closes_bars(JUMPS)) == [(7, "above_upper"), (10, "below_lower")]
    out = [i + 1 for i, p in enumerate(pct) if p is not None and (p > 1 or p < 0)]
    assert [m for m, _ in fired(percent_b("while", length=5, mult=1.0), closes_bars(JUMPS))] == out
    # Si el tramo empieza ya fuera (la primera evaluable, la 7, con %B > 1), no tiene anterior: no
    # suena.
    assert fired(alarm, closes_bars(JUMPS[2:])) == [(8, "below_lower")]


def test_percent_b_with_closed_bands_neither_sounds_nor_counts_as_previous() -> None:
    # 3 velas planas (bandas cerradas, %B None) entre una dentro y una fuera: el "anterior" de la
    # de fuera es la de dentro, de antes de las planas, así que suena.
    closes = [100.0, 101.0, 100.0, 100.0, 100.0, 100.0, 100.0, 104.0]
    pct = indicators.percent_b(closes, 3, 1.0)
    assert pct[2] is not None and 0 <= pct[2] <= 1 and pct[4:6] == [None, None]
    assert fired(percent_b(length=3, mult=1.0), closes_bars(closes)) == [(8, "above_upper")]


def test_percent_b_across_a_gap_uses_the_bars_there_are() -> None:
    minutes = [1, 2, 3, 4, 5, 6, 60, 61, 62, 63, 64, 65, 66, 67]
    bars = closes_bars(JUMPS, minutes)
    assert fired(percent_b(length=5, mult=1.0), bars) == [(60, "above_upper"), (63, "below_lower")]


def test_percent_b_values_match_the_indicators_of_the_panel() -> None:
    # Paridad: el %B y las bandas de cada aviso son exactamente los de `indicators` sobre la serie
    # entera (la alarma solo guarda las `length` últimas velas).
    closes = [round(100000 + 900 * math.sin(i / 7) + 40 * math.sin(i * 1.3) + i, 1)
              for i in range(400)]  # fmt: skip
    length, mult = 20, 2.0
    bands = indicators.bollinger(closes, length, mult)
    pct = indicators.percent_b(closes, length, mult)
    alerts = replay.replay([percent_b("while")], closes_bars(closes))
    assert len(alerts) > 10
    for a in alerts:
        i = minute(a) - 1
        assert a.close == closes[i]
        assert dict(a.values) == {"pct_b": pct[i], "upper": bands.upper[i], "lower": bands.lower[i]}
    expected = [i + 1 for i, p in enumerate(pct) if p is not None and (p > 1 or p < 0)]
    assert [minute(a) for a in alerts] == expected


@pytest.mark.parametrize(
    ("params", "error"),
    [
        ({"length": 1}, "params.length"),
        ({"length": 20.0}, "params.length"),
        ({"length": True}, "params.length"),
        ({"mult": 0}, "params.mult"),
        ({"mult": "2"}, "params.mult"),
        ({"period": 20}, "unknown params: period"),
    ],
)
def test_percent_b_rejects_wrong_params(params: dict[str, Any], error: str) -> None:
    with pytest.raises(ValueError, match=error):
        percent_b(**params)


# --- Empezar más tarde: el vivo solo ve su calentamiento ------------------------------------


def holds(alarm: AlarmSpec, rows: list[Row]) -> list[set[str]]:
    """Dice qué reglas de `alarm` se cumplen en cada vela, sin el `trigger` ni lo que calla.

    Es la condición de cada regla, vela a vela: con `"cross"`, que se cumpla en dos velas seguidas
    es una condición en curso (un toque repetido, el %B fuera de las bandas), que solo suena al
    empezar.
    """
    closes = [r[3] for r in rows]
    if alarm.path.endswith(":PercentB"):
        pct = indicators.percent_b(closes, alarm.params["length"], alarm.params["mult"])
        out = [set[str]() for _ in rows]
        for i, p in enumerate(pct):
            if p is not None and p > 1:
                out[i].add("above_upper")
            if p is not None and p < 0:
                out[i].add("below_lower")
        return [rules & set(alarm.rules) for rules in out]
    level = alarm.params["level"]
    if alarm.trigger == "while":
        rule = alarm.rules[0]
        return [{rule} if (c >= level if rule == "close_above" else c <= level) else set()
                for c in closes]  # fmt: skip
    mode = alarm.params["mode"]
    out = [set[str]()]
    for (_, _, _, prev_close), (_, high, low, close) in itertools.pairwise(rows):
        up, down = (close, close) if mode == "close" else (high, low)
        rules = {f"{mode}_up"} if prev_close < level <= up else set()
        rules |= {f"{mode}_down"} if prev_close > level >= down else set()
        out.append(rules & set(alarm.rules))
    return out


def late_starts(alarm: AlarmSpec, rows: list[Row], alerts: list[Alert]) -> dict[str, int]:
    """Elige las velas `k` desde las que empezar más tarde, cada una con el porqué.

    El vivo repite desde `k` y la primera vela que suena como con toda la historia es la
    `k + lead`. Se eligen `k` fijos y otros que ponen esa vela justo en un borde: en un aviso, en
    la vela siguiente a un aviso, y en medio de una condición en curso (si la regla la admite).
    """
    lead, n = alarm.lead, len(rows)
    sounded = [minute(a) - 1 for a in alerts if minute(a) - 1 > lead]
    starts = {"fixed early": 1, "fixed middle": n // 2 + 7, "fixed late": n - lead - 40}
    starts["on an alert"] = sounded[3] - lead
    starts["right after an alert"] = sounded[5] + 1 - lead
    rules = holds(alarm, rows)
    ongoing = [i for i in range(lead + 2, n) if rules[i - 1] & rules[i]]
    if ongoing:
        starts["in an ongoing condition"] = ongoing[len(ongoing) // 2] - lead
    return starts


@pytest.mark.parametrize(
    ("alarm", "tick"),
    [
        (price(), 50.0),
        (price(), 0.1),
        (price(side="above"), 50.0),
        (price(side="below"), 50.0),
        (price(mode="close"), 50.0),
        (price(mode="close"), 0.1),
        (price(mode="close", side="below"), 50.0),
        (price("while", side="above"), 50.0),
        (price("while", side="below"), 50.0),
        (percent_b(), 50.0),
        (percent_b(), 0.1),
        (percent_b(length=5, mult=1.0), 0.1),
        (percent_b("while"), 50.0),
        (percent_b("while", length=5, mult=1.0), 0.1),
    ],
    ids=lambda x: f"{x.params}-{x.trigger}" if isinstance(x, AlarmSpec) else f"tick{x}",
)
def test_starting_later_with_the_lead_gives_the_same_alerts(alarm: AlarmSpec, tick: float) -> None:
    # Lo que hace el vivo en cada ciclo: repetir desde una vela k, con solo el calentamiento
    # (`lead`) antes de lo nuevo. Desde la vela k + lead, los avisos tienen que ser exactamente
    # los de repetir toda la historia (`Alert` compara todos sus campos: id, regla, `values`,
    # cierre), o el id del vivo y el del Lab no cuadrarían.
    is_percent_b = alarm.path.endswith(":PercentB")
    rows = random_rows(7, tick, 2000, bounded=not is_percent_b)
    if is_percent_b:
        # Con bandas cerradas, el "anterior" de un "cross" puede quedar antes del calentamiento
        # (docs/alarmas.md): el cierre camina libre para que estas historias no tengan ninguna.
        length, mult = alarm.params["length"], alarm.params["mult"]
        assert None not in indicators.percent_b([r[3] for r in rows], length, mult)[length - 1 :]
    alerts = replay.replay([alarm], toy_bars(rows))
    assert len(alerts) > 50
    starts = late_starts(alarm, rows, alerts)
    if alarm.trigger == "while" or alarm.params.get("mode") != "close":
        # Tras un `close_up` la vela siguiente parte de encima: con "close" no hay condición que
        # dure. En las demás, la historia tiene que tener alguna.
        assert "in an ongoing condition" in starts
    for why, k in starts.items():
        later = replay.replay([alarm], toy_bars(rows[k:], list(range(k + 1, len(rows) + 1))))
        expected = [a for a in alerts if minute(a) - 1 >= k + alarm.lead]
        assert later == expected, why


# --- Sobre el catálogo y por la línea de órdenes ----------------------------------------------


def cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Lanza `python -m cayiforge.alarms` con `args`."""
    command = [sys.executable, "-m", "cayiforge.alarms", *args]
    return subprocess.run(command, capture_output=True, text=True, env=env, check=False)


def test_the_cli_replays_a_catalog_with_its_warmup(tmp_path: Path) -> None:
    # Cierres de los minutos 1 a 8; el tramo empieza en el minuto 4, y lo de antes es el
    # calentamiento: con "cross", la vela 4 ya tiene anterior (la 3) y suena.
    catalog = tmp_path / "catalog"
    ParquetDataCatalog(str(catalog)).write_data(
        closes_bars([99000.0, 99000.0, 99500.0, 100500.0, 99000.0, 99000.0, 100200.0, 99000.0])
    )
    path = write(tmp_path, "btc-100k", toml())
    out = cli("replay", str(path), "--start", "1970-01-01T00:04", "--end", "1970-01-01T00:08",
              "--catalog", str(catalog))  # fmt: skip
    assert out.returncode == 0, out.stderr
    alerts = [Alert.from_json(line) for line in out.stdout.splitlines()]
    assert [(minute(a), a.rule) for a in alerts] == [
        (4, "touch_up"), (5, "touch_down"), (7, "touch_up")
    ]  # fmt: skip
    assert "3 alerts (1 touch_down, 2 touch_up) on 4 BTC-USD-PERP.HYPERLIQUID 1m bars" in out.stderr
    # Ni calentamiento a medias ni huecos. El aviso del árbol sucio depende de git, no del catálogo.
    assert "warning: the catalog" not in out.stderr
    assert alerts == replay.replay_catalog(
        [config.load(path)], replay.utc("1970-01-01T00:04"), replay.utc("1970-01-01 00:08Z"),
        catalog,
    ).alerts  # fmt: skip
    text = cli("replay", str(path), "--start", "1970-01-01T00:04", "--end", "1970-01-01T00:08",
               "--catalog", str(catalog), "--text")  # fmt: skip
    assert text.stdout.splitlines()[0].split("\t") == [
        "1970-01-01 00:04", "btc-100k", "touch_up", "100500.0",
        "high=100500.0", "level=100000.0", "prev_close=99500.0",
    ]  # fmt: skip
    assert len(text.stdout.splitlines()) == 3


def test_the_warmup_is_counted_in_bars_and_looks_back_past_a_gap(tmp_path: Path) -> None:
    # Como el vivo: tras un hueco de 26 minutos justo antes del tramo, calienta con las velas de
    # antes del hueco, y la primera del tramo ya suena.
    catalog = tmp_path / "catalog"
    closes = [99000.0, 99000.0, 99500.0, 100500.0, 99000.0]
    ParquetDataCatalog(str(catalog)).write_data(closes_bars(closes, minutes=[1, 2, 3, 30, 31]))
    done = replay.replay_catalog([price()], replay.utc("1970-01-01T00:30"),
                                 replay.utc("1970-01-01T00:40"), catalog)  # fmt: skip
    assert [(minute(a), a.rule) for a in done.alerts] == [(30, "touch_up"), (31, "touch_down")]
    assert (done.bars, done.unwarmed) == (2, 0)
    # El hueco del catálogo se cuenta y se dice: el vivo pediría esas velas a la API.
    assert done.gaps == [replay.Gap(26, replay.utc("1970-01-01T00:30"))]
    # Si el catálogo empieza dentro del calentamiento, lo dice: de 2 velas, solo hay 1 antes.
    late = replay.replay_catalog([price()], replay.utc("1970-01-01T00:02"),
                                 replay.utc("1970-01-01T00:40"), catalog)  # fmt: skip
    assert (late.bars, late.unwarmed) == (4, 1)
    path = write(tmp_path, "btc-100k", toml())
    out = cli("replay", str(path), "--start", "1970-01-01T00:02", "--end", "1970-01-01T00:40",
              "--catalog", str(catalog))  # fmt: skip
    assert out.returncode == 0 and "the first bar of the range could not sound" in out.stderr
    assert "(missing: 26 bars before 1970-01-01 00:30)" in out.stderr


@pytest.mark.parametrize(
    ("alarm", "start", "unwarmed"),
    [
        (price("while", side="above", level=2.0), 1, 0),  # solo mira la vela evaluada
        (price(level=2.0), 3, 0),  # 2 antes: la ventana de 3
        (price(level=2.0), 2, 1),
        (price(level=2.0, mode="failed_break", within=1), 3, 1),  # 3 antes (within + 2); hay 2
        (percent_b("while", length=3, mult=0.1), 3, 0),  # 2 antes: su %B
        (percent_b(length=3, mult=0.1), 3, 1),  # 3 antes: también el %B de la anterior
        (percent_b(length=3, mult=0.1), 4, 0),
    ],
)  # fmt: skip
def test_the_warmup_warning_counts_the_bars_that_really_cannot_sound(
    tmp_path: Path, alarm: AlarmSpec, start: int, unwarmed: int
) -> None:
    # El aviso cuenta las primeras velas del tramo que no suenan como con toda la historia
    # (`lead`), ni una de más: desde la siguiente, los avisos son los del catálogo entero.
    rows = [(1.0, 1.0, 1.0, 1.0), (1.0, 3.0, 1.0, 3.0), (3.0, 3.0, 1.0, 1.0)] * 4
    catalog = tmp_path / "catalog"
    ParquetDataCatalog(str(catalog)).write_data(toy_bars(rows))
    begin = replay.utc(f"1970-01-01T00:{start:02}")
    done = replay.replay_catalog([alarm], begin, replay.utc("1970-01-01T01:00"), catalog)
    assert done.unwarmed == unwarmed
    after = start + unwarmed
    warmed = [a for a in replay.replay([alarm], toy_bars(rows)) if minute(a) >= after]
    assert warmed and [a for a in done.alerts if minute(a) >= after] == warmed


def test_the_cli_refuses_to_start_with_a_key(tmp_path: Path) -> None:
    path = write(tmp_path, "btc-100k", toml())
    env = {**os.environ, "HYPERLIQUID_TESTNET_PK": "not-a-key"}
    out = cli("replay", str(path), "--start", "2026-12-01", "--end", "2026-12-02", env=env)
    assert out.returncode != 0
    assert "HYPERLIQUID_TESTNET_PK" in out.stderr and "not-a-key" not in out.stderr
    assert out.stdout == ""


def test_the_cli_says_what_is_wrong(tmp_path: Path) -> None:
    path = write(tmp_path, "other", toml())
    out = cli("replay", str(path), "--start", "2026-12-01", "--end", "2026-12-02")
    assert out.returncode == 2 and "must match its file name" in out.stderr
    empty = cli("replay", str(write(tmp_path, "btc-100k", toml())), "--start", "2026-12-01",
                "--end", "2026-12-02", "--catalog", str(tmp_path / "none"))  # fmt: skip
    assert empty.returncode == 1 and "no 1m bars of BTC-USD-PERP.HYPERLIQUID" in empty.stderr


@pytest.mark.parametrize(
    ("body", "dates", "error"),
    [
        (None, ("2026-12-01", "2026-12-02"), "No such file"),
        (toml(path="cayiforge.alarms.nope:X"), ("2026-12-01", "2026-12-02"),
         "cayiforge.alarms.nope"),
        (toml(bar='["1m"]').replace('"[', "[").replace(']"', "]"), ("2026-12-01", "2026-12-02"),
         "data.bar"),
        (toml().replace("level = 100000", "level = " + "9" * 400), ("2026-12-01", "2026-12-02"),
         "params.level"),
        (toml(), ("2026-12-02", "2026-12-01"), "must be before --end"),
    ],
)  # fmt: skip
def test_the_cli_says_what_is_wrong_without_a_traceback(
    tmp_path: Path, body: str | None, dates: tuple[str, str], error: str
) -> None:
    path = tmp_path / "btc-100k.toml"
    if body is not None:
        path.write_text(body)
    out = cli("replay", str(path), "--start", dates[0], "--end", dates[1])
    assert out.returncode == 2 and error in out.stderr and "Traceback" not in out.stderr


def test_the_cli_fails_closed_without_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Un $CREDENTIALS_DIRECTORY que no se puede leer: no arranca, con un mensaje.
    path = write(tmp_path, "btc-100k", toml())
    locked = tmp_path / "credentials"
    locked.mkdir(mode=0)
    try:
        env = {**os.environ, "CREDENTIALS_DIRECTORY": str(locked)}
        out = cli("replay", str(path), "--start", "2026-12-01", "--end", "2026-12-02", env=env)
    finally:
        locked.chmod(0o700)
    assert out.returncode == 1 and "Permission denied" in out.stderr
    assert "Traceback" not in out.stderr and out.stdout == ""
    # El código cambia en disco mientras repite: falla sin avisos y sin traceback.
    catalog = tmp_path / "catalog"
    ParquetDataCatalog(str(catalog)).write_data(closes_bars([99000.0, 99000.0, 100500.0]))
    argv = ["replay", str(path), "--start", "1970-01-01", "--end", "1970-01-02",
            "--catalog", str(catalog)]  # fmt: skip
    main = importlib.import_module("cayiforge.alarms.__main__").main
    monkeypatch.setattr(config, "code_sha256", lambda path: "0" * 64)
    with pytest.raises(SystemExit, match="code changed during the run"):
        main(argv)
    assert capsys.readouterr().out == ""


def test_the_cli_says_when_an_alarm_does_not_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Una alarma que importa algo que no está: un mensaje y el código 2, como los otros errores.
    def broken(path: object) -> type[Alarm]:
        raise ImportError("No module named 'missing'")

    monkeypatch.setattr(config, "alarm_class", broken)
    main = importlib.import_module("cayiforge.alarms.__main__").main
    path = write(tmp_path, "btc-100k", toml())
    with pytest.raises(SystemExit) as exit_info:
        main(["replay", str(path), "--start", "2026-12-01", "--end", "2026-12-02"])
    assert exit_info.value.code == 2 and "No module named 'missing'" in capsys.readouterr().err
