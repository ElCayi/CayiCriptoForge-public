"""La configuración de una alarma: un TOML en `configs/alarms/<nombre>.toml`, y sus dos hashes.

    name = "btc-100k"          # slug [a-z0-9-], hasta 40; igual que el nombre del archivo
    urgent = true              # opcional (false): lo urgente se repetirá en vivo; no cambia
                               # dónde suena

    [data]
    instrument = "BTC-USD-PERP.HYPERLIQUID"
    bar = "1m"                 # de cayiforge.data.bars.INTERVALS

    [alarm]
    path = "cayiforge.alarms.price:PriceLevel"   # solo del paquete cayiforge.alarms
    params = { level = 100000.0 }                # los valida la propia alarma
    trigger = "cross"          # opcional: "cross" (por defecto) o "while"

`trigger = "cross"` da un aviso cuando la condición empieza (pasa de falsa a verdadera frente a
la vela anterior); `"while"`, uno en cada vela cerrada mientras se cumpla.

`alarm_sha256` es "lo que decide dónde suena": el código de la alarma (su módulo y su clase), sus
parámetros resueltos (también los de por defecto), el `trigger`, el instrumento y el intervalo.
Ni el nombre ni `urgent`: renombrarla o cambiar su urgencia no la convierte en otra alarma. El
motor común va aparte (`engine_sha256`), como `strategy_sha256` y `simulator_sha256` en el
registro de pruebas: un pulido del motor no cambia los ids, pero el aviso dice con qué motor sonó.

Los dos hashes son los del código que cargó este proceso, no los del disco (como
`trials.loaded_strategy_sha256`): el de una alarma se toma justo antes de importar su módulo, y el
del motor, una vez por proceso. `replay` comprueba al acabar que el disco sigue igual, y si no,
falla: los avisos no serían de ningún código que se pueda nombrar.

Regla para un proceso largo (el panel): importa `cayiforge.alarms.replay` al arrancar. El hash del
motor se toma al importarlo; si antes ya tenía cargado un módulo del motor (`data/bars.py`) y el
archivo cambió entre medias, se firmaría con el hash nuevo lo que calcula el código viejo, y
`code_changed` no lo vería.
"""

from __future__ import annotations

import functools
import hashlib
import importlib
import importlib.util
import json
import math
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from nautilus_trader.trading.strategy import Strategy

from cayiforge.alarms.alert import INSTRUMENT, SLUG, is_int
from cayiforge.backtest.trials import code_sha256, integral
from cayiforge.data.bars import INTERVALS

if TYPE_CHECKING:  # base.py importa este módulo
    from cayiforge.alarms.base import Alarm

PACKAGE = "cayiforge.alarms"
TRIGGERS = ("cross", "while")
SRC = Path(__file__).resolve().parents[2]  # src/
# El motor común: lo que, sin ser de una alarma concreta, decide dónde suena. Fuera quedan
# __main__.py (solo interpreta la línea de órdenes), lab.py (apunta las repeticiones del Lab: si
# estuviera dentro, retocar el registro cambiaría el `engine_sha256` de todos los avisos) y cada
# alarma (su módulo va en `alarm_sha256`). Un test comprueba que todo módulo del paquete está en
# uno de esos sitios.
ENGINE = (
    "cayiforge/alarms/__init__.py",
    "cayiforge/alarms/alert.py",
    "cayiforge/alarms/base.py",
    "cayiforge/alarms/config.py",
    "cayiforge/alarms/replay.py",
    "cayiforge/data/bars.py",  # el único sitio que decide la hora de una vela
    "cayiforge/indicators.py",
)
LOADED_ALARMS: dict[str, str] = {}  # módulo de alarma: el hash de su código al importarlo


@dataclass(frozen=True)
class AlarmSpec:
    """Una alarma validada, con sus parámetros resueltos por la propia alarma.

    Se construye siempre resuelta, también a mano: `params` pasa por `resolve_params` y queda
    inmutable (un `MappingProxyType`), y `alarm_sha256`, `warmup`, `lead` y `rules` se calculan
    al construirla.

    :raises ValueError: si algo no vale (`from_dict` dice qué).
    """

    name: str
    instrument: str
    bar: str
    path: str  # "cayiforge.alarms.<módulo>:<Clase>"
    params: Mapping[str, Any] = field(default_factory=dict)
    trigger: str = "cross"
    urgent: bool = False
    alarm_sha256: str = field(init=False)
    warmup: int = field(init=False)  # las velas que necesita (`Alarm.warmup_for`)
    lead: int = field(init=False)  # las previas para sonar como con más historia (`lead_for`)
    rules: tuple[str, ...] = field(init=False)  # las que pueden sonar (`Alarm.rules_for`)

    def __post_init__(self) -> None:
        """Valida los campos, resuelve los parámetros y calcula el hash y el calentamiento.

        El vivo evalúa la última de las `LIVE_CLOSED_BARS` velas cerradas que ve: le caben
        `warmup` hasta `LIVE_CLOSED_BARS` y `lead` hasta una menos.
        """
        from cayiforge.alarms.base import LIVE_CLOSED_BARS  # base.py importa este módulo

        if not isinstance(self.name, str) or SLUG.fullmatch(self.name) is None:
            raise ValueError(
                f"alarm name must be a slug of [a-z0-9-], 1 to 40 long; got {self.name!r}"
            )
        if not isinstance(self.urgent, bool):
            raise ValueError(f"urgent must be true or false, got {self.urgent!r}")
        if not isinstance(self.instrument, str) or INSTRUMENT.fullmatch(self.instrument) is None:
            raise ValueError(
                f"data.instrument must be an instrument id like 'BTC-USD-PERP.HYPERLIQUID', "
                f"got {self.instrument!r}"
            )
        if not isinstance(self.bar, str) or self.bar not in INTERVALS:
            raise ValueError(f"data.bar must be one of {', '.join(INTERVALS)}; got {self.bar!r}")
        if self.trigger not in TRIGGERS:
            raise ValueError(f"alarm.trigger must be 'cross' or 'while', got {self.trigger!r}")
        if not isinstance(self.params, Mapping):
            raise ValueError("alarm.params must be a table")
        cls = alarm_class(self.path)
        params = cls.resolve_params(self.params, self.trigger)
        for name, x in params.items():
            if not plain(x):
                raise ValueError(
                    f"{cls.__name__}.resolve_params gave {name} = {x!r}: a resolved param is a "
                    "str, a bool, an int or a finite float"
                )
        warmup = cls.warmup_for(params, self.trigger)
        if not is_int(warmup) or not 1 <= warmup <= LIVE_CLOSED_BARS:
            raise ValueError(
                f"the alarm needs {warmup!r} bars to evaluate (warmup_for), and it must be "
                f"from 1 to {LIVE_CLOSED_BARS}: the closed bars the live alarm sees"
            )
        lead = cls.lead_for(params, self.trigger)
        if not is_int(lead) or not warmup - 1 <= lead <= LIVE_CLOSED_BARS - 1:
            raise ValueError(
                f"the alarm needs {lead!r} bars before the first one it evaluates (lead_for), "
                f"and it must be from {warmup - 1} (warmup_for - 1) to {LIVE_CLOSED_BARS - 1}: "
                "the live alarm evaluates the last of the closed bars it sees"
            )
        rules = cls.rules_for(params, self.trigger)
        if (
            not isinstance(rules, tuple)
            or not rules
            or len(set(rules)) != len(rules)
            or not set(rules) <= set(cls.RULES)
        ):
            raise ValueError(
                f"{cls.__name__}.rules_for gave {rules!r}: a tuple of its RULES, without repeats "
                "and with at least one"
            )
        object.__setattr__(self, "params", MappingProxyType(dict(params)))
        object.__setattr__(self, "warmup", warmup)
        object.__setattr__(self, "lead", lead)
        object.__setattr__(self, "rules", rules)
        object.__setattr__(self, "alarm_sha256", alarm_sha256(self))

    def __hash__(self) -> int:
        """Usa el nombre, `alarm_sha256` y `urgent`, y así una alarma cabe en un `set`.

        `params` no es hashable (un `MappingProxyType`), y no hace falta: `alarm_sha256` ya
        resume los parámetros, el código, el `trigger`, el instrumento y la vela. Dos alarmas
        iguales tienen los tres iguales.
        """
        return hash((self.name, self.alarm_sha256, self.urgent))


def plain(x: object) -> bool:
    """Dice si `x` puede ser un parámetro resuelto: str, bool, int o float finito."""
    return isinstance(x, str | bool | int) or (isinstance(x, float) and math.isfinite(x))


def load(path: Path) -> AlarmSpec:
    """Lee y valida la alarma del TOML `path`.

    :raises ValueError: si falta o sobra algo, el nombre no es un slug igual al del archivo, el
        `path` no es de `cayiforge.alarms`, el intervalo no existe, el `trigger` no es uno de
        los dos, o la alarma rechaza sus parámetros.
    """
    with path.open("rb") as f:
        raw = tomllib.load(f)
    spec = from_dict(raw)
    if spec.name != path.stem:
        raise ValueError(f"alarm name {spec.name!r} must match its file name {path.stem!r}")
    return spec


def from_dict(raw: dict[str, Any]) -> AlarmSpec:
    """Construye y valida una alarma a partir del dict de su TOML (`load`, sin el archivo)."""
    unknown(raw, {"name", "urgent", "data", "alarm"}, "")
    data, alarm = section(raw, "data"), section(raw, "alarm")
    unknown(data, {"instrument", "bar"}, "data.")
    unknown(alarm, {"path", "params", "trigger"}, "alarm.")
    return AlarmSpec(
        name=raw.get("name", ""),  # AlarmSpec valida cada campo
        instrument=data.get("instrument", ""),
        bar=data.get("bar", ""),
        path=alarm.get("path", ""),
        params=alarm.get("params", {}),
        trigger=alarm.get("trigger", "cross"),
        urgent=raw.get("urgent", False),
    )


def section(raw: dict[str, Any], name: str) -> dict[str, Any]:
    """Devuelve la tabla `name` del TOML, que tiene que estar."""
    table = raw.get(name)
    if not isinstance(table, dict):
        raise ValueError(f"the alarm needs a [{name}] table")
    return table


def unknown(table: dict[str, Any], allowed: set[str], prefix: str) -> None:
    """Falla si `table` trae claves que no están en `allowed`: una errata no pasa callada."""
    if extra := sorted(set(table) - allowed):
        raise ValueError(f"unknown alarm keys: {', '.join(prefix + k for k in extra)}")


def split_path(path: object) -> tuple[str, str]:
    """Comprueba que `path` es "cayiforge.alarms.<módulo>:<Clase>" y lo parte en módulo y clase.

    Un solo nivel: nada de subpaquetes, así que las alarmas son los módulos del paquete.

    :raises ValueError: si no lo es: una alarma solo se carga de su paquete.
    """
    if not isinstance(path, str) or path.count(":") != 1:
        raise ValueError(f"alarm.path must be 'module:Class', got {path!r}")
    module, name = path.split(":")
    if not own_module(module) or not name.isidentifier():
        raise ValueError(
            f"alarm.path must be a module inside {PACKAGE} (no subpackages), got {path!r}"
        )
    return module, name


def own_module(module: str) -> bool:
    """Dice si `module` es un módulo del paquete, de un solo nivel ("cayiforge.alarms.price")."""
    own = module.removeprefix(PACKAGE + ".")
    return own != module and own.isidentifier()


def alarm_class(path: object) -> type[Alarm]:
    """Importa la clase de alarma de `path` ("cayiforge.alarms.<módulo>:<Clase>").

    Antes de importar el módulo por primera vez, toma el hash de su código (`loaded_sha256`).

    :raises ValueError: si `path` no es del paquete, lo que nombra no es una alarma definida en
        ese mismo módulo, o además es una `Strategy`.
    """
    from cayiforge.alarms.base import Alarm  # base.py importa este módulo

    module, name = split_path(path)
    if module not in sys.modules:
        loaded_sha256(module)
    cls = getattr(importlib.import_module(module), name, None)
    if not (isinstance(cls, type) and issubclass(cls, Alarm) and cls.RULES):
        raise ValueError(f"{path} is not an alarm (a subclass of Alarm with its RULES)")
    if issubclass(cls, Strategy):
        raise ValueError(f"{path} is a Strategy: an alarm never is (it could send orders)")
    if cls.__module__ != module:  # su hash es el de su módulo (`alarm_sha256`)
        raise ValueError(f"{path} is defined in {cls.__module__}, not in {module}")
    return cls


def module_file(module: str) -> Path:
    """Devuelve el archivo del módulo `module`, sin importarlo."""
    spec = importlib.util.find_spec(module)
    if spec is None or spec.origin is None:
        raise ValueError(f"cannot find the module {module}")
    return Path(spec.origin)


def loaded_sha256(module: str) -> str:
    """Devuelve el hash del código del módulo de alarma `module` que cargó este proceso.

    Lo toma del disco la primera vez que se pide: `alarm_class`, justo antes de importarlo, o
    `Alarm.__init_subclass__`, al definirse la clase si otro código lo importó antes.
    """
    if module not in LOADED_ALARMS:
        LOADED_ALARMS[module] = code_sha256(module_file(module))
    return LOADED_ALARMS[module]


def digest(obj: object) -> str:
    """Calcula el sha256 del JSON canónico de `obj`, sin NaN ni infinitos.

    El de `trials.digest` (3.0 como 3), que no rechaza NaN: un NaN en un hash daría un JSON que no
    es JSON.
    """
    text = json.dumps(
        integral(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(text.encode()).hexdigest()


def alarm_sha256(spec: AlarmSpec) -> str:
    """Calcula el hash de lo que decide dónde suena una alarma.

    sha256 del JSON canónico de `{code, class, params, trigger, instrument, bar}`, con `code` el
    hash del árbol sintáctico de su módulo que cargó este proceso (`loaded_sha256`, el mismo
    cálculo que el de las estrategias) y los `params` ya resueltos.
    """
    module, name = split_path(spec.path)
    return digest(
        {
            "code": loaded_sha256(module),
            "class": name,
            "params": dict(spec.params),
            "trigger": spec.trigger,
            "instrument": spec.instrument,
            "bar": spec.bar,
        }
    )


def engine_sha256(src: Path = SRC) -> str:
    """Calcula el hash del motor común de las alarmas: los módulos de `ENGINE`, como están en disco.

    El JSON canónico de `{archivo: trials.code_sha256}`.
    """
    return digest({name: code_sha256(src / name) for name in ENGINE})


@functools.cache
def loaded_engine_sha256() -> str:
    """Devuelve el hash del motor que cargó este proceso: el del disco, la primera vez.

    `replay.py` lo pide al importarse, cuando ya están importados casi todos los módulos del motor.
    """
    return engine_sha256()


def code_changed(alarms: Sequence[AlarmSpec]) -> list[str]:
    """Dice qué código cambió en disco desde que este proceso lo cargó: el motor o las alarmas."""
    changed = ["engine"] if engine_sha256() != loaded_engine_sha256() else []
    modules = sorted({split_path(a.path)[0] for a in alarms})
    return changed + [m for m in modules if code_sha256(module_file(m)) != loaded_sha256(m)]
