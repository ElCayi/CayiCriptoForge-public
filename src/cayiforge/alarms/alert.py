"""El aviso: un registro por disparo de una alarma, igual en el Lab y en vivo.

Una línea JSON canónica (claves ordenadas, sin espacios, sin NaN). Su `id` sale solo de lo que
decide dónde suena (la alarma, la regla y la vela), así que el Lab y el vivo se comparan por él:
los `values` pueden diferir en el último decimal (una EMA con otro calentamiento) y se comparan
con tolerancia. El texto que leerá Cayi no va aquí: se genera del aviso al entregarlo, y así se
puede cambiar la redacción sin tocar la historia.
"""

import dataclasses
import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Self, TypeGuard

from cayiforge.data.bars import INTERVALS

VERSION = 1
# `missed` ("me perdí N velas", solo en vivo) no está: lo diseña la ronda 4, con sus campos.
KINDS = ("alert",)
SLUG = re.compile(r"[a-z0-9-]{1,40}")
RULE = re.compile(r"[a-z0-9_]{1,40}")  # también las claves de `values`
SHA256 = re.compile(r"[0-9a-f]{64}")
INSTRUMENT = re.compile(r"[A-Z0-9-]+\.[A-Z0-9_]+")  # un InstrumentId: BTC-USD-PERP.HYPERLIQUID
JS_SAFE = 2**53  # de aquí en adelante, JavaScript ya no representa todos los enteros
FIELDS = (
    "v", "id", "kind", "alarm", "alarm_sha256", "engine_sha256", "rule", "instrument", "bar",
    "bar_close", "close", "values", "urgent", "detected_at",
)  # fmt: skip


def alert_id(alarm_sha256: str, rule: str, bar_close: int) -> str:
    """Calcula el id de un aviso: 16 hex del sha256 de la versión, la alarma, la regla y la vela.

    No depende de `values`, `close`, `alarm` (el nombre), `urgent` ni `detected_at`: renombrar
    una alarma o cambiar su urgencia no cambia dónde suena, y el Lab y el vivo pueden diferir en
    el último decimal de un indicador.

    :param bar_close: el cierre de la vela, en ms UTC.
    """
    key = f"{VERSION}|{alarm_sha256}|{rule}|{bar_close}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def finite(x: float | None) -> float | None:
    """Pasa NaN e infinitos a None, que en JSON es null; lo demás, a float."""
    if x is None or not math.isfinite(x):
        return None
    return float(x)


@dataclass(frozen=True)
class Alert:
    """Un aviso: qué alarma sonó, por qué regla y en qué vela cerrada.

    Inmutable, también `values` (un `MappingProxyType`). El `id` se calcula al construirlo.

    :param bar_close: cierre de la vela que lo disparó, en ms UTC (= `ts_event` / 10⁶). En ms y
        no en ns: un entero en ns pasa de 2⁵³ y JavaScript lo redondearía.
    :param values: claves fijas por regla, el umbral y lo que lo cruzó, al menos una; NaN o
        infinito pasan a None.
    :param detected_at: solo en vivo, cuándo se evaluó, en ms. En el Lab, None.
    """

    alarm: str
    alarm_sha256: str
    engine_sha256: str
    rule: str
    instrument: str
    bar: str
    bar_close: int
    close: float
    values: Mapping[str, float | None]
    urgent: bool = False
    detected_at: int | None = None
    kind: str = "alert"
    v: int = VERSION
    id: str = field(init=False)

    def __post_init__(self) -> None:
        """Valida los campos, congela `values` y calcula el `id`."""
        checks = {
            "v": type(self.v) is int and self.v == VERSION,
            "kind": isinstance(self.kind, str) and self.kind in KINDS,
            "alarm": matches(SLUG, self.alarm),
            "rule": matches(RULE, self.rule),
            "alarm_sha256": matches(SHA256, self.alarm_sha256),
            "engine_sha256": matches(SHA256, self.engine_sha256),
            "instrument": matches(INSTRUMENT, self.instrument),
            "bar": isinstance(self.bar, str) and self.bar in INTERVALS,
            "bar_close": is_int(self.bar_close) and 0 <= self.bar_close < JS_SAFE,
            "detected_at": self.detected_at is None
            or (is_int(self.detected_at) and self.detected_at >= 0),
            "urgent": isinstance(self.urgent, bool),
            "close": is_number(self.close) and math.isfinite(self.close),
        }
        if wrong := [name for name, ok in checks.items() if not ok]:
            raise ValueError(f"invalid alert fields: {', '.join(wrong)}")
        if not self.values:  # toda regla de hoy da al menos el umbral (o el %B y sus bandas)
            raise ValueError("an alert has at least one value")
        values = {}
        for k, x in sorted(self.values.items()):
            if not matches(RULE, k) or not (x is None or is_number(x)):
                raise ValueError(f"invalid alert value {k!r}: {x!r}")
            values[k] = finite(x)
        object.__setattr__(self, "close", float(self.close))
        object.__setattr__(self, "values", MappingProxyType(values))
        object.__setattr__(self, "id", alert_id(self.alarm_sha256, self.rule, self.bar_close))

    def __hash__(self) -> int:
        """Usa el `id`: dos avisos iguales tienen el mismo, y así un aviso cabe en un `set`."""
        return hash(self.id)

    def to_dict(self) -> dict[str, object]:
        """Devuelve el aviso como dict de tipos JSON, con todos los campos del formato."""
        out = {name: getattr(self, name) for name in FIELDS}
        out["values"] = dict(self.values)
        return out

    def to_json(self) -> str:
        """Escribe el aviso como una línea JSON canónica: claves ordenadas, sin espacios ni NaN."""
        return json.dumps(
            self.to_dict(),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
            ensure_ascii=False,
        )

    @classmethod
    def from_json(cls, line: str) -> Self:
        """Lee un aviso de su línea JSON, que tiene que ser la que escribe `to_json`.

        El `id` solo cubre la versión, `alarm_sha256`, la regla y la vela: un `id` que no casa
        delata un cambio en ellos, pero no en `close`, `values`, `alarm`, `urgent` ni
        `engine_sha256`. Esto valida el formato, no la integridad (el registro tendrá la suya).
        Solo se admite la línea canónica, con o sin un salto de línea al final: una clave
        repetida, un 1e999 que se leería como infinito o un entero donde va un float darían, al
        volver a escribirla, otra línea.

        :raises ValueError: si no es JSON (NaN e infinitos tampoco), faltan o sobran campos,
            alguno no vale, el `id` no es el que sale de sus campos o no es canónica.
        """
        text = line.removesuffix("\n")
        data = json.loads(text, parse_constant=no_constant)
        if not isinstance(data, dict) or sorted(data) != sorted(FIELDS):
            raise ValueError(f"an alert has exactly the fields {', '.join(FIELDS)}")
        given = data.pop("id")
        values = data.pop("values")
        if not isinstance(values, dict):
            raise ValueError("alert values must be an object")
        alert = cls(values=values, **data)
        if alert.id != given:
            raise ValueError(f"alert id {given!r} does not match its fields ({alert.id})")
        if alert.to_json() != text:
            raise ValueError("an alert line must be canonical, as to_json writes it")
        return alert

    def replace(self, **changes: object) -> Self:
        """Devuelve una copia con `changes` (el `id` se vuelve a calcular)."""
        return dataclasses.replace(self, **changes)


def no_constant(name: str) -> None:
    """Rechaza `NaN`, `Infinity` y `-Infinity` al leer un aviso: no son JSON."""
    raise ValueError(f"an alert line has no {name}")


def matches(pattern: re.Pattern[str], x: object) -> bool:
    """Dice si `x` es una cadena que encaja entera en `pattern`."""
    return isinstance(x, str) and pattern.fullmatch(x) is not None


def is_int(x: object) -> TypeGuard[int]:
    """Dice si `x` es un entero de verdad (bool es un int en Python, pero no aquí)."""
    return isinstance(x, int) and not isinstance(x, bool)


def is_number(x: object) -> TypeGuard[int | float]:
    """Dice si `x` es un int o un float, sin bool."""
    return isinstance(x, int | float) and not isinstance(x, bool)
