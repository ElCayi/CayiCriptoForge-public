"""Configuración del backtest: entra un TOML y sale un dict del todo resuelto.

El dict se guarda con cada ejecución. Todos los campos tienen valor por defecto salvo la selección
de datos y la estrategia, así que la config guardada recoge todos los valores que determinaron la
ejecución, incluso los que el TOML no mencionaba.
"""

import dataclasses
import json
import tomllib
import warnings
from dataclasses import dataclass, field
from pathlib import Path

from cayiforge.backtest import hl_rules
from cayiforge.backtest.margin import MARKET_BUFFER_BPS


@dataclass(frozen=True)
class Data:
    """Qué barras se usan: instrumento, intervalo y rango de fechas."""

    instrument: str  # id en el catálogo del que salen los precios, p. ej. "BTCUSDT-PERP.BINANCE"
    bar: str  # intervalo como en cayiforge.data.bars.INTERVALS: "1m", "1h"...
    start: str | None = None  # fecha o fecha y hora ISO, UTC; incluida. None = primera barra
    end: str | None = None  # excluida. None = última barra
    catalog: str = "data/catalog"
    # Barras con las que se ejecutan las órdenes y se vigilan funding y liquidación: más finas que
    # las de la estrategia para ver dónde se llenaría una orden dentro de su barra. Se añaden antes
    # que las de la estrategia, así que en un mismo instante el mercado ya está al día cuando
    # decide.
    execution_bar: str = "1m"
    # Fracción máxima de barras de ejecución que pueden faltar dentro de las de la estrategia
    # (minutos sin vigilar fills ni liquidación); por encima, el run falla.
    max_unwatched_share: float = 0.01


@dataclass(frozen=True)
class Account:
    """La cuenta al empezar."""

    capital: float = 10_000.0  # USDC
    # El ajuste de apalancamiento por activo de Hyperliquid: margen inicial = nocional /
    # apalancamiento. Limita la posición que deja abrir el exchange; cuánta se usa lo decide la
    # estrategia.
    leverage: float = 1.0
    # "isolated" (por defecto): solo su margen aislado respalda la posición, el
    # margen inicial de lo que se abre (nocional / leverage) más lo que se le añada; si se
    # liquida, se pierde ese margen y no más. "cross": toda la cuenta. Reglas en docs/backtest.md.
    margin_mode: str = "isolated"
    # Solo en isolated: margen mínimo que se asigna al abrir una posición (como añadirle margen en
    # Hyperliquid). 0 = solo el margen inicial.
    isolated_margin: float = 0.0


@dataclass(frozen=True)
class Rules:
    """Reglas oficiales de Hyperliquid para BTC con que se simula: los valores de una fila.

    Sin valores por defecto escritos aquí: los da la tabla con fecha (`hl_rules.toml`, fuera del
    hash del simulador), la fila en vigor el día en que se construye la config (`current_rules`).
    Así, cuando Hyperliquid cambia una regla, se añade una fila y este archivo no cambia. La
    config guardada lleva los cinco valores, y repetirla los usa tal cual.
    """

    taker_fee: float  # fracción del nocional, nivel 0
    maker_fee: float
    max_leverage: float  # BTC, para posiciones de menos de 150M USD de nocional
    # Hyperliquid: el margen de mantenimiento es la mitad del inicial al apalancamiento máximo.
    maintenance_margin: float
    size_increment: str  # lote de BTC (szDecimals 5), también con precios de Binance


def current_rules() -> Rules:
    """Devuelve las reglas de Hyperliquid que rigen hoy: los valores de `hl_rules.current`."""
    return Rules(**hl_rules.values(hl_rules.current()))


@dataclass(frozen=True)
class Venue:
    """Supuestos del modelo de Hyperliquid para BTC: lo que no es una regla oficial con fecha.

    Las reglas oficiales (comisiones, apalancamiento máximo, mantenimiento y lote), en `Rules`.
    """

    # En contra en cada orden a mercado (y liquidación a mercado), más allá del cierre de la barra.
    slippage_bps: float = 1.5
    # Colchón de envío de las órdenes a mercado, en pb: su margen se comprueba al cierre más este
    # colchón (backtest/margin.py), porque en live salen como límite IOC a ese precio. Las
    # estrategias calculan su tamaño con el de por defecto.
    market_buffer_bps: float = MARKET_BUFFER_BPS
    funding_instrument: str = "BTC-USD-PERP.HYPERLIQUID"
    # Antes de la historia de funding de Hyperliquid (2023-05-12), cada pago de BTCUSDT de Binance
    # da uno de Hyperliquid = intercepto × horas + factor × tasa de Binance. Por defecto, sin
    # intercepto y con el cociente de sus medias de 2023-05 a 2026-10: el modelo que mejor predice
    # el coste acumulado fuera de muestra (docs/backtest.md, con el afín 3,935e-6/h y 1,448).
    funding_proxy_instrument: str = "BTCUSDT-PERP.BINANCE"  # "": tasa fija = intercepto por hora
    funding_proxy_factor: float = 1.93
    funding_proxy_intercept: float = 0.0  # por hora


@dataclass(frozen=True)
class Strategy:
    """Qué estrategia se ejecuta y con qué parámetros."""

    path: str  # "módulo:Clase"; su clase de config es "módulo:ClaseConfig"
    params: dict = field(default_factory=dict)


@dataclass(frozen=True)
class RunConfig:
    """Una ejecución completa.

    :raises ValueError: si la familia está vacía, si el apalancamiento no es un entero entre 1 y el
        máximo del activo, o si el capital no es positivo.
    """

    name: str
    # Grupo de pruebas que se juzgan juntas: cuantas más tiene, más alto el listón del DSR
    # (docs/backtest.md). Obligatorio: empezar una familia nueva tiene que ser un acto visible.
    family: str
    data: Data
    strategy: Strategy
    account: Account = Account()
    venue: Venue = Venue()
    # Las reglas de Hyperliquid con que se simula; por defecto, las que rigen al construirla.
    rules: Rules = field(default_factory=current_rules)

    def __post_init__(self) -> None:
        if not self.family.strip():
            raise ValueError("family cannot be empty")
        lev = self.account.leverage
        if lev != int(lev) or not 1 <= lev <= self.rules.max_leverage:
            # Hyperliquid solo acepta apalancamientos enteros, de 1 al máximo del activo.
            raise ValueError(f"leverage {lev} is not an integer in [1, {self.rules.max_leverage}]")
        if self.account.capital <= 0:
            raise ValueError("capital must be positive")
        if self.account.margin_mode not in ("cross", "isolated"):
            raise ValueError(f"margin_mode {self.account.margin_mode!r}: 'cross' or 'isolated'")
        if not 0 <= self.account.isolated_margin <= self.account.capital:
            raise ValueError("isolated_margin must be between 0 and the capital")

    def to_dict(self) -> dict:
        """Pasa la config, secciones incluidas, a dicts anidados, listos para JSON."""
        return dataclasses.asdict(self)


# Campos que versiones anteriores guardaban en config.json y ya no existen. Se descartan para
# poder repetir aquellas ejecuciones (con el modelo actual). Un campo quitado sin apuntarlo aquí
# deja sin leer los lanzamientos del registro que lo traen: el de una demo se compara entonces
# sin la cuenta (`trials.tried`), y su copia se reconoce de más, no de menos.
RETIRED = {"venue": {"funding_fallback_rate"}}
# Las reglas oficiales que hasta la tabla con fecha vivían en `venue`, con su valor escrito en
# cada config guardada. En una config de entonces (un lanzamiento del registro, el config.json de
# un run) pasan a `rules` con ese valor: se repite con las reglas con que se ejecutó.
MOVED_TO_RULES = hl_rules.VALUES


def from_dict(d: dict) -> RunConfig:
    """Construye una RunConfig a partir de un dict con la forma del TOML.

    Las reglas de Hyperliquid (`rules`): las que traiga, sobre las que rigen hoy. Con las cinco
    (una config guardada), tal cual, sin leer la tabla; con alguna (un `[rules]` a mano, para una
    prueba de estrés), el resto de la fila en vigor; sin ninguna, esa fila.

    :raises TypeError: si el dict trae una clave desconocida (que no sea de las retiradas); no se
        ignora en silencio.
    :raises ValueError: si no trae `family`, o hace falta la tabla de reglas y no vale.
    """
    d = dict(d)
    if "family" not in d:
        raise ValueError(
            "config without family: the group of trials judged together, whose count raises "
            "the DSR bar (docs/backtest.md); choose one"
        )
    venue = dict(d.get("venue", {}))
    asked = {k: venue.pop(k) for k in MOVED_TO_RULES if k in venue} | dict(d.pop("rules", {}))
    if asked:
        d["venue"] = venue
        if not set(hl_rules.VALUES) <= set(asked):
            asked = dataclasses.asdict(current_rules()) | asked
        d["rules"] = Rules(**asked)
    sections = {"data": Data, "strategy": Strategy, "account": Account, "venue": Venue}
    for key, cls in sections.items():
        if key in d:
            fields = {k: v for k, v in d[key].items() if k not in RETIRED.get(key, ())}
            d[key] = cls(**fields)
    return RunConfig(**d)


def load(path: str | Path, family: str | None = None) -> RunConfig:
    """Carga un TOML, o el config.json guardado con una ejecución anterior (para repetirla).

    `family` completa la de una config que no la trae (las de antes de existir); no puede
    cambiar la que trae.

    Un config.json de una versión anterior se repite como se ejecutó, con un aviso, para que
    ninguna ejecución antigua cambie de resultado en silencio: sin `margin_mode`, en cross (el
    defecto de entonces); sin `execution_bar`, con las barras de la estrategia (no había otras);
    sin `slippage_bps`, sin slippage; sin `rules`, con las reglas de Hyperliquid que traía en su
    `venue` (de antes de la tabla con fecha); sin `funding_proxy_*`, con la tasa fija por hora que
    se asumía antes del funding de Hyperliquid (su `funding_fallback_rate`); con el proxy pero sin
    `funding_proxy_intercept`, de antes de que existiera, con intercepto 0. Los cambios del
    propio simulador desde entonces (el commit está en run.json) sí pueden mover el resultado.
    """
    path = Path(path)
    if path.suffix != ".json":
        return from_dict(with_family(tomllib.loads(path.read_text()), family))
    d = with_family(json.loads(path.read_text()), family)
    venue = d.get("venue", {})
    old_rate = venue.get("funding_fallback_rate", 0.0000125)
    legacy = {
        # Antes del proxy de Binance: tasa fija por hora (`funding_fallback_rate`), sin instrumento.
        ("venue", "funding_proxy_instrument"): "",
        ("venue", "funding_proxy_factor"): 0.0,
        # Con el proxy pero sin intercepto, la config es de antes de que existiera: sin él.
        ("venue", "funding_proxy_intercept"): (
            0.0 if "funding_proxy_instrument" in venue else old_rate
        ),
        ("account", "margin_mode"): "cross",
        ("data", "execution_bar"): d.get("data", {}).get("bar"),
        ("venue", "slippage_bps"): 0.0,
    }
    for (section, key), value in legacy.items():
        if key not in d.get(section, {}):
            warnings.warn(
                f"{path}: config without {key}, from an older version; repeated with "
                f"{key} = {value!r}, as it ran",
                stacklevel=2,
            )
            d[section] = {**d.get(section, {}), key: value}
    return from_dict(d)


def with_family(d: dict, family: str | None) -> dict:
    """Pone `family` a una config que no la trae.

    :raises ValueError: si la trae y es otra.
    """
    if family is None or d.get("family") == family:
        return d
    if "family" in d:
        raise ValueError(f"the config is in family {d['family']!r}, not {family!r}")
    return {**d, "family": family}
