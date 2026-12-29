"""Los indicadores de Python dan exactamente lo mismo que los del panel (`web/src/indicators.ts`).

La tabla `fixtures/indicators-cases.json` la comparten este test y
`web/test/indicators-shared.test.mjs`; sus esperados salen del TypeScript (cómo regenerarlos, en
la propia tabla). La comparación es exacta: los dos hacen las mismas operaciones de coma flotante
en el mismo orden, y JSON guarda cada número con los dígitos justos para leer el mismo double.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from cayiforge import indicators

TABLE = json.loads((Path(__file__).parent / "fixtures" / "indicators-cases.json").read_text())
CASES: list[dict[str, Any]] = TABLE["cases"]
ERRORS: dict[str, Any] = TABLE["errors"]
MIN_CASES = 12  # una tabla vaciada por error no pasa en blanco (como en el test del panel)

BY_NAME: dict[str, Callable[[list[float], int, float], object]] = {
    "sma": lambda values, length, _mult: indicators.sma(values, length),
    "ema": lambda values, length, _mult: indicators.ema(values, length),
    "stdev": lambda values, length, _mult: indicators.stdev(values, length),
    "bollinger": indicators.bollinger,
    "percent_b": indicators.percent_b,
}


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_python_indicators_match_the_shared_table_exactly(case: dict[str, Any]) -> None:
    values: list[float] = case["values"]
    length: int = case["length"]
    mult: float = case["mult"]
    expected: dict[str, Any] = case["expected"]
    bands = indicators.bollinger(values, length, mult)
    assert indicators.sma(values, length) == expected["sma"]
    assert indicators.ema(values, length) == expected["ema"]
    assert indicators.stdev(values, length) == expected["stdev"]
    assert bands._asdict() == expected["bollinger"]
    assert indicators.percent_b(values, length, mult) == expected["percent_b"]
    assert indicators.percent_b(values, length, mult, bands) == expected["percent_b"]


def test_the_shared_table_covers_every_indicator() -> None:
    assert sorted(ERRORS["functions"]) == sorted(BY_NAME)
    assert len(CASES) >= MIN_CASES


@pytest.mark.parametrize("name", ERRORS["functions"])
@pytest.mark.parametrize("length", ERRORS["lengths"], ids=repr)
def test_a_length_that_is_not_a_positive_integer_raises(name: str, length: object) -> None:
    with pytest.raises(ValueError, match="length must be a positive integer"):
        # A propósito, lo que no es un int de 1 en adelante: el tipo dice int.
        BY_NAME[name](ERRORS["values"], cast(int, length), ERRORS["mult"])
