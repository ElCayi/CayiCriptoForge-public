"""Los indicadores de un gráfico de precio como los enseña el panel, para `studies=` de `/chart`.

Calcula con `cayiforge.indicators` (la misma definición que `web/src/indicators.ts`) lo que
`studiesOf` de `web/src/studies.ts` calcula en el navegador: las EMA del cierre, las bandas de
Bollinger, el %B y las EMA del volumen, calentados con las velas de antes del run (`warmup` de
`/chart`), que no salen. Cada línea lleva el nombre con que la copia el panel (Alt+C): "EMA 20",
"BB 20 2.0 middle", "%B 20 2.0", "Volume EMA 5".

Nunca un tercer cálculo: las cuentas son las de `cayiforge.indicators`, y aquí solo se elige qué
se calcula, sobre qué velas y cómo se llama. tests/test_panel_parity.py pasa las mismas velas por
esto y por `studiesOf` del panel, y falla si dan un solo bit distinto.
"""

import re
from collections.abc import Sequence
from typing import NamedTuple

from cayiforge import indicators

# Lo que se puede pedir de cada uno: `ema` y `volume_ema`, sus velas; `bb` y `percent_b`, sus
# velas y sus desviaciones.
KINDS = {"ema": 1, "bb": 2, "percent_b": 2, "volume_ema": 1}
# Los de fábrica del panel (DEFAULT_SETTINGS de studies.ts), en el orden de studiesOf: las medias,
# las bandas, las medias del volumen y el %B. La prueba los compara con los del panel.
DEFAULT = "ema:20,ema:50,bb:20:2,volume_ema:5,volume_ema:10,percent_b:20:2"
# Los rangos de los campos del panel (LENGTH_RANGE y MULT_RANGE de studies.ts): con más de 300
# velas, la EMA empezaría el run aún fría con las 1000 de calentamiento (chart.WARMUP).
MIN_LENGTH, MAX_LENGTH = 2, 300
MIN_MULT, MAX_MULT = 0.5, 5.0
# Las líneas de indicador por petición (las bandas son tres): el panel pide como mucho 8 (las de
# fábrica). Sin tope, una URL de 2-4 KB pedía cientos de líneas y gigas de memoria (revisor-27, I1).
MAX_LINES = 16
# Solo cifras ASCII: `int` y `float` admitirían también espacios, "_", "+", "2e0" o cifras de otras
# escrituras.
LENGTH = re.compile(r"[0-9]+")
MULT = re.compile(r"[0-9]+(\.[0-9]+)?")


class Study(NamedTuple):
    """Un indicador pedido: cuál (`kind`, de KINDS), de cuántas velas y de cuántas desviaciones.

    Las desviaciones (`mult`), solo en las bandas y el %B.
    """

    kind: str
    length: int
    mult: float | None = None


def parse(text: str) -> list[Study]:
    """Lee lo que pide `studies=`: "default", solo, o una lista como "ema:20,bb:20:2,volume_ema:5".

    Vacío, ninguno. Uno repetido sale una vez: daría las mismas líneas. Las velas, en cifras
    (`[0-9]+`); las desviaciones, también, con un decimal si lo llevan (`2`, `2.5`).

    :raises ValueError: con un indicador que no existe, `default` dentro de una lista, sin sus
        números, fuera de sus rangos o con más de MAX_LINES líneas; el mensaje dice qué se puede
        pedir.
    """
    if not text:
        return []
    if text == "default":
        text = DEFAULT
    out: list[Study] = []
    for part in text.split(","):
        kind, *numbers = part.split(":")
        if kind == "default":
            raise ValueError("default goes alone, not in a list")
        if kind not in KINDS:
            raise ValueError(f"unknown study {kind!r}; valid: {', '.join(KINDS)}, or default alone")
        if len(numbers) != KINDS[kind]:
            shape = f"{kind}:<length>" + (":<mult>" if KINDS[kind] == 2 else "")
            raise ValueError(f"{part!r} must be {shape}")
        if not LENGTH.fullmatch(numbers[0]) or (
            len(numbers) == 2 and not MULT.fullmatch(numbers[1])
        ):
            mult_too = " and its mult, a decimal (2.5)" if KINDS[kind] == 2 else ""
            raise ValueError(f"{part!r}: its length must be digits (20){mult_too}")
        length = int(numbers[0])
        mult = float(numbers[1]) if len(numbers) == 2 else None
        if not MIN_LENGTH <= length <= MAX_LENGTH:
            raise ValueError(f"{part!r}: length must be from {MIN_LENGTH} to {MAX_LENGTH}")
        if mult is not None and not MIN_MULT <= mult <= MAX_MULT:
            raise ValueError(f"{part!r}: mult must be from {MIN_MULT} to {MAX_MULT}")
        study = Study(kind, length, mult)
        if study not in out:
            out.append(study)
    if line_count(out) > MAX_LINES:
        raise ValueError(
            f"{line_count(out)} indicator lines asked; at most {MAX_LINES} per request "
            "(bb gives 3, each of the others 1)"
        )
    return out


def line_count(studies: Sequence[Study]) -> int:
    """Cuenta las líneas que dan `studies`: tres las bandas y una cada uno de los demás."""
    return sum(3 if s.kind == "bb" else 1 for s in studies)


def band_params(length: int, mult: float) -> str:
    """Escribe los parámetros de unas bandas como la leyenda del panel: "20 2.0", "20 2.5"."""
    # `bandParams` de studies.ts: un entero, con un decimal; si no, como lo escribe JS, que para
    # los de MULT_RANGE (un decimal) es lo mismo que repr.
    return f"{length} {mult:.1f}" if mult.is_integer() else f"{length} {mult!r}"


def lines(
    studies: Sequence[Study],
    closes: Sequence[float],
    volumes: Sequence[float],
    warm_closes: Sequence[float],
    warm_volumes: Sequence[float],
) -> dict[str, list[float | None]]:
    """Calcula las líneas de `studies` en cada vela, por su nombre en lo que copia el panel.

    Sobre los cierres (o los volúmenes) de las velas de antes, `warm_closes` (`warm_volumes`),
    seguidos de los de las velas, `closes` (`volumes`); solo salen las de las velas, un valor
    por vela, None donde aún no hay velas suficientes.
    """
    all_closes = [*warm_closes, *closes]
    all_volumes = [*warm_volumes, *volumes]
    skip, skip_volume = len(warm_closes), len(warm_volumes)
    out: dict[str, list[float | None]] = {}
    for s in studies:
        if s.kind == "ema":
            out[f"EMA {s.length}"] = indicators.ema(all_closes, s.length)[skip:]
        elif s.kind == "volume_ema":
            out[f"Volume EMA {s.length}"] = indicators.ema(all_volumes, s.length)[skip_volume:]
        elif s.kind == "bb":
            assert s.mult is not None
            bands = indicators.bollinger(all_closes, s.length, s.mult)
            name = f"BB {band_params(s.length, s.mult)}"
            for line, values in bands._asdict().items():
                out[f"{name} {line}"] = values[skip:]
        else:
            assert s.mult is not None
            name = f"%B {band_params(s.length, s.mult)}"
            out[name] = indicators.percent_b(all_closes, s.length, s.mult)[skip:]
    return out
