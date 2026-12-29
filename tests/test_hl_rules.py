"""Las reglas de Hyperliquid con fecha (backtest/hl_rules.py): la tabla, su validador y lector."""

import datetime as dt
import re
import tomllib
from pathlib import Path

import pytest

from cayiforge.backtest import hl_rules
from cayiforge.backtest.hl_rules import CHEAPER, HARDER, SAME

# Las filas publicadas, por su fecha y sus valores: una fila vieja no se edita, se añade otra
# detrás (y aquí). `measured` y `source` sí se ponen al día.
PUBLISHED = [
    {
        "since": "2025-05-05",
        "taker_fee": 0.00045,
        "maker_fee": 0.00015,
        "max_leverage": 40.0,
        "maintenance_margin": 0.0125,
        "size_increment": "0.00001",
    },
]
ROW = """
[[rules]]
since = 2025-05-05
source = "https://example.org/fees"
measured = 2026-12-10
taker_fee = 0.00045
maker_fee = 0.00015
max_leverage = 40
maintenance_margin = 0.0125
size_increment = "0.00001"
"""
# Otra fila, medio año después: sube el taker.
LATER = ROW.replace("2025-05-05", "2025-11-01").replace("0.00045", "0.0005")
A = PUBLISHED[0] | {"source": "https://example.org/fees", "measured": "2026-12-10"}
B = A | {"since": "2025-11-01", "taker_fee": 0.0005}


def table(tmp_path: Path, text: str) -> Path:
    """Escribe una tabla de juguete y devuelve su ruta."""
    path = tmp_path / "hl_rules.toml"
    path.write_text(text)
    return path


def problems(text: str) -> list[str]:
    """Lo que dice el validador de una tabla escrita como TOML."""
    return hl_rules.problems(tomllib.loads(text))


def test_the_real_table_is_valid_and_keeps_its_published_rows() -> None:
    rows = hl_rules.rows()
    assert [{k: row[k] for k in PUBLISHED[0]} for row in rows[: len(PUBLISHED)]] == PUBLISHED
    assert len(rows) == len(PUBLISHED)  # una fila nueva se apunta también aquí, a la vista
    assert all(set(row) == set(hl_rules.KEYS) for row in rows)
    assert all(dt.date.fromisoformat(row["measured"]) for row in rows)
    assert all(row["source"].startswith("https://") for row in rows)


def test_the_rows_come_ready_for_json(tmp_path: Path) -> None:
    assert hl_rules.rows(table(tmp_path, ROW + LATER)) == [A, B]


@pytest.mark.parametrize(
    ("day", "taker"),
    [
        ("2025-05-05", 0.00045),
        ("2025-10-31", 0.00045),
        ("2025-11-01", 0.0005),
        ("2030-01-01", 0.0005),
    ],
)
def test_the_current_row_is_the_last_in_force_that_day(day: str, taker: float) -> None:
    assert hl_rules.current(dt.date.fromisoformat(day), [A, B])["taker_fee"] == taker


def test_no_row_in_force_before_the_first() -> None:
    with pytest.raises(ValueError, match="no row .* was in force on 2025-05-04"):
        hl_rules.current(dt.date(2025, 5, 4), [A, B])


def test_the_default_table_and_day_are_the_real_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    assert hl_rules.current() == hl_rules.rows()[-1]
    # La tabla se busca al llamar, no al importar: un test puede poner otra.
    monkeypatch.setattr(hl_rules, "today", lambda: dt.date(2025, 5, 5))
    assert hl_rules.current()["since"] == "2025-05-05"


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("", "must have \\[\\[rules\\]\\] rows and nothing else"),
        (ROW + "\n[other]\nx = 1\n", "must have \\[\\[rules\\]\\] rows and nothing else"),
        ("rules = []", "at least one"),
        (ROW.replace("maker_fee = 0.00015\n", ""), "row 1: it lacks maker_fee"),
        (ROW + 'note = "x"\n', "row 1: unknown note"),
        (ROW.replace("since = 2025-05-05", 'since = "2025-05-05"'), "row 1: since = .* not a date"),
        (ROW.replace("2026-12-10", "2026-12-10T00:00:00"), "row 1: measured = .* not a date"),
        (ROW.replace("https://", "http://"), "row 1: source = .* not an https address"),
        # Revisor de la tanda B, m-3 y m-5 (sonda P3): lo que antes pasaba.
        (ROW.replace("https://example.org/fees", "https://"), "row 1: source = 'https://' is not"),
        (
            ROW.replace("https://example.org/fees", "https://x"),
            "row 1: source = 'https://x' is not",
        ),
        (
            ROW.replace("measured = 2026-12-10", "measured = 2025-05-04"),
            "row 1: measured = 2025-05-04 is before since = 2025-05-05",
        ),
        (
            ROW.replace("measured = 2026-12-10", "measured = 2926-12-10"),
            "row 1: measured = 2926-12-10 is after today .*: a typo in the year",
        ),
        (
            ROW.replace("= 40\n", f"= 1{'0' * 400}\n"),
            "row 1: max_leverage = 1000.* is not a number",
        ),
        (ROW.replace("0.00045", f"1{'0' * 400}"), "row 1: taker_fee = 1000.* is not a number"),
        # El 0,045 % escrito como porcentaje.
        (ROW.replace("0.00045", "0.045"), "row 1: taker_fee = 0.045 is not a fraction"),
        (ROW.replace("0.00015", "-0.01"), "row 1: maker_fee = -0.01 is not a fraction"),
        (ROW.replace("0.00015", "0.0005"), "row 1: taker_fee = 0.00045 is below maker_fee"),
        (ROW.replace("0.00045", "true"), "row 1: taker_fee = True is not a number"),
        (ROW.replace("0.00045", "nan"), "row 1: taker_fee = nan is not a number"),
        (ROW.replace("= 40", "= 40.5"), "row 1: max_leverage = 40.5 is not an integer"),
        (ROW.replace("= 40", "= 0"), "row 1: max_leverage = 0 is not an integer from 1 up"),
        (ROW.replace("= 40", "= 50"), "row 1: maintenance_margin = 0.0125 is not 1 / \\(2 x"),
        (ROW.replace('"0.00001"', "0.00001"), "row 1: size_increment = 1e-05 is not a power"),
        (ROW.replace("0.00001", "0.00002"), "row 1: size_increment = '0.00002' is not a power"),
        (ROW.replace("0.00001", "0.000010"), "row 1: size_increment = '0.000010' is not a power"),
        (ROW.replace("0.00001", "1E-5"), "row 1: size_increment = '1E-5' is not a power"),
        (ROW.replace("0.00001", "10"), "row 1: size_increment = '10' is not a power"),
        (LATER + ROW, "row 2: since 2025-05-05 is not after the one of row 1"),
        (ROW + ROW, "row 2: since 2025-05-05 is not after"),
        (ROW + ROW.replace("2025-05-05", "2025-11-01"), "row 2: no value differs from row 1"),
    ],
)
def test_the_validator_says_which_row_and_what(text: str, said: str) -> None:
    assert any(re.search(said, p) for p in problems(text)), problems(text)


def test_a_valid_table_has_no_problems() -> None:
    assert problems(ROW) == []
    # Medida el día en que entra en vigor, y mañana en UTC (el margen de la hora local): valen.
    assert problems(ROW.replace("measured = 2026-12-10", "measured = 2025-05-05")) == []
    tomorrow = dt.datetime.now(dt.UTC).date() + dt.timedelta(days=1)
    assert problems(ROW.replace("2026-12-10", tomorrow.isoformat())) == []
    assert problems(ROW + LATER) == []
    # Un entero como float y un rebate de maker (negativo) valen.
    assert problems(ROW.replace("= 40", "= 40.0").replace("0.00015", "-0.0001")) == []


def test_a_table_that_is_not_valid_is_not_read(tmp_path: Path) -> None:
    path = table(tmp_path, ROW.replace("0.00045", "0.045"))
    with pytest.raises(ValueError, match="hl_rules.toml: row 1: taker_fee = 0.045"):
        hl_rules.rows(path)
    with pytest.raises(ValueError, match="cannot be read \\(TOMLDecodeError"):
        hl_rules.rows(table(tmp_path, "[[rules"))
    with pytest.raises(ValueError, match="cannot be read \\(FileNotFoundError"):
        hl_rules.rows(tmp_path / "missing.toml")
    # Un entero enorme es un ValueError como los demás, no un OverflowError que nadie recoge.
    with pytest.raises(ValueError, match="max_leverage = 1000.* is not a number"):
        hl_rules.rows(table(tmp_path, ROW.replace("= 40\n", f"= 1{'0' * 400}\n")))


def test_the_values_are_the_five_that_move_the_simulation() -> None:
    assert hl_rules.values(A) == {k: A[k] for k in hl_rules.VALUES}
    assert set(hl_rules.values(A)) == set(hl_rules.VALUES)


def test_the_changes_between_two_rules_are_only_of_values() -> None:
    assert hl_rules.changes(A, A | {"measured": "2027-01-01", "source": "https://x"}) == []
    assert hl_rules.changes(A, B) == [{"field": "taker_fee", "from": 0.00045, "to": 0.0005}]
    both = B | {"max_leverage": 20.0, "maintenance_margin": 0.025}
    assert [c["field"] for c in hl_rules.changes(A, both)] == [
        "taker_fee",
        "max_leverage",
        "maintenance_margin",
    ]
    # El lote, como decimal: el mismo escrito de otra forma no es un cambio.
    assert hl_rules.changes(A, A | {"size_increment": "0.000010"}) == []
    assert hl_rules.changes(A, A | {"size_increment": "0.0001"}) == [
        {"field": "size_increment", "from": "0.00001", "to": "0.0001"}
    ]
    # Solo los valores, sin fechas: lo que lleva una config.
    assert hl_rules.changes(hl_rules.values(A), B) == hl_rules.changes(A, B)
    assert hl_rules.changes({}, A)[0] == {"field": "taker_fee", "from": None, "to": 0.00045}


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({}, SAME),
        ({"measured": "2027-01-01"}, SAME),
        ({"taker_fee": 0.0005}, HARDER),
        ({"maker_fee": 0.0002}, HARDER),
        ({"max_leverage": 20.0, "maintenance_margin": 0.025}, HARDER),
        ({"taker_fee": 0.0005, "maker_fee": 0.0002, "max_leverage": 20.0}, HARDER),
        ({"taker_fee": 0.0004}, CHEAPER),
        ({"taker_fee": 0.0}, CHEAPER),
        ({"maker_fee": 0.0}, CHEAPER),
        ({"maintenance_margin": 0.01}, CHEAPER),
        ({"max_leverage": 50.0}, CHEAPER),
        # Mixto: sube uno y baja otro.
        ({"taker_fee": 0.0005, "maker_fee": 0.0001}, CHEAPER),
        ({"max_leverage": 50.0, "maintenance_margin": 0.02}, CHEAPER),
        # El lote no tiene orden: distinto, se repite.
        ({"size_increment": "0.0001"}, CHEAPER),
        ({"size_increment": "0.000001"}, CHEAPER),
        ({"taker_fee": 0.0005, "size_increment": "0.0001"}, CHEAPER),
        # Lo que no se puede comparar.
        ({"taker_fee": None}, CHEAPER),
        ({"taker_fee": "0.0005"}, CHEAPER),
    ],
)
def test_rules_compare_as_same_harder_or_cheaper(change: dict, said: str) -> None:
    assert hl_rules.compare(A | change, A) == said


def test_rules_that_lack_a_value_compare_as_cheaper() -> None:
    assert hl_rules.compare({k: v for k, v in A.items() if k != "maker_fee"}, A) == CHEAPER
    assert hl_rules.compare({}, A) == CHEAPER


def test_described_gives_the_whole_row_of_some_values() -> None:
    day = dt.date(2026, 1, 1)
    assert hl_rules.described(hl_rules.values(B), day, [A, B]) == B
    # Unos valores fijados a mano a los de una fila anterior: esa fila.
    assert hl_rules.described(hl_rules.values(A), day, [A, B]) == A
    # Los de una fila que aún no regía ese día, o los de ninguna: sin fecha ni fuente.
    custom = {"since": None, "source": None, "measured": None}
    assert hl_rules.described(hl_rules.values(B), dt.date(2025, 6, 1), [A, B]) == (
        custom | hl_rules.values(B)
    )
    free = hl_rules.values(A) | {"taker_fee": 0.0}
    assert hl_rules.described(free, day, [A, B]) == custom | free
    # Vuelta a los valores de antes: la última fila que los tiene.
    again = A | {"since": "2026-03-01"}
    assert hl_rules.described(hl_rules.values(A), dt.date(2026, 4, 1), [A, B, again]) == again
    assert hl_rules.described(hl_rules.values(A)) == hl_rules.rows()[-1]


def test_the_rows_that_entered_after_a_seal() -> None:
    a, b = hl_rules.values(A), hl_rules.values(B)
    sealed, later = dt.date(2025, 9, 1), dt.date(2026, 1, 1)
    assert hl_rules.entered(a, sealed, dt.date(2025, 10, 31), [A, B]) == []
    assert hl_rules.entered(a, sealed, dt.date(2025, 11, 1), [A, B]) == [B]
    assert hl_rules.entered(a, sealed, later, [A]) == []
    # Sellada ya con la segunda: nada entró después.
    assert hl_rules.entered(b, dt.date(2025, 12, 1), later, [A, B]) == []
    # Una fila añadida tarde, con un `since` anterior al sello: también sale.
    late = B | {"since": "2025-08-01"}
    assert hl_rules.entered(a, sealed, later, [A, late]) == [late]
    # Ida y vuelta: las dos marcas, aunque hoy rijan otra vez los valores sellados.
    back = A | {"since": "2025-12-01"}
    assert hl_rules.entered(a, sealed, later, [A, B, back]) == [B, back]
    assert hl_rules.entered(a, dt.date(2025, 12, 15), later, [A, B, back]) == []
    # Los sellados no son los de ninguna fila de entonces: desde la que regía ese día.
    other = a | {"taker_fee": 0.0004}
    assert hl_rules.entered(other, sealed, later, [A, B]) == [A, B]
    assert hl_rules.entered(other, dt.date(2025, 1, 1), later, [A, B]) == [A, B]
    assert hl_rules.entered(a, hl_rules.today()) == []
