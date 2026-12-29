"""Lo que admite `studies=` de /chart (`panel/studies.py`, `parse`): su forma y su tope de líneas.

Con qué indicadores coincide con el panel lo mira tests/test_panel_parity.py; aquí, lo que se
rechaza y con qué mensaje.
"""

import pytest

from cayiforge.panel import studies


def emas(n: int) -> str:
    """`n` EMA distintas: "ema:2,ema:3,…"."""
    return ",".join(f"ema:{length}" for length in range(2, 2 + n))


@pytest.mark.parametrize(
    ("text", "lines"),
    [("default", 8), (emas(16), 16), (f"{emas(13)},bb:20:2", 16), (f"{emas(15)},ema:2", 15)],
)
def test_up_to_sixteen_lines_are_served(text: str, lines: int) -> None:
    assert studies.line_count(studies.parse(text)) == lines


@pytest.mark.parametrize(
    ("text", "lines"),
    [
        (emas(17), 17),
        (f"{emas(14)},bb:20:2", 17),
        ("bb:20:2,bb:21:2,bb:22:2,bb:23:2,bb:24:2,ema:9,ema:10", 17),
        # Cien EMA, lo de "todas de 2 a 300" que tumbaba la máquina, se rechazan sin calcular.
        (emas(100), 100),
    ],
)
def test_more_than_sixteen_lines_are_refused_with_the_reason(text: str, lines: int) -> None:
    with pytest.raises(ValueError) as refused:
        studies.parse(text)
    assert str(refused.value) == (
        f"{lines} indicator lines asked; at most 16 per request (bb gives 3, each of the others 1)"
    )


@pytest.mark.parametrize(
    ("text", "message"),
    [
        # Solo cifras ASCII: ni espacios, ni "_", ni signo, ni otras escrituras, ni exponente.
        ("ema: 20", "'ema: 20': its length must be digits (20)"),
        ("ema:2_0", "'ema:2_0': its length must be digits (20)"),
        ("ema:+20", "'ema:+20': its length must be digits (20)"),
        (
            "ema:\u0662\u0660",
            "'ema:\u0662\u0660': its length must be digits (20)",
        ),
        ("bb:20:2e0", "'bb:20:2e0': its length must be digits (20) and its mult, a decimal (2.5)"),
        ("bb:20:2.", "'bb:20:2.': its length must be digits (20) and its mult, a decimal (2.5)"),
        ("bb:20:.5", "'bb:20:.5': its length must be digits (20) and its mult, a decimal (2.5)"),
        ("bb:20: 2", "'bb:20: 2': its length must be digits (20) and its mult, a decimal (2.5)"),
        ("bb:20:nan", "'bb:20:nan': its length must be digits (20) and its mult, a decimal (2.5)"),
        # `default`, solo: en una lista no vale.
        ("default,ema:9", "default goes alone, not in a list"),
        ("ema:9,default", "default goes alone, not in a list"),
        ("EMA:20", "unknown study 'EMA'; valid: ema, bb, percent_b, volume_ema, or default alone"),
        (
            "ema:20,,ema:50",
            "unknown study ''; valid: ema, bb, percent_b, volume_ema, or default alone",
        ),
    ],
)
def test_only_plain_digits_and_default_alone(text: str, message: str) -> None:
    with pytest.raises(ValueError) as refused:
        studies.parse(text)
    assert str(refused.value) == message


def test_plain_numbers_are_read() -> None:
    assert studies.parse("ema:020,bb:20:2,percent_b:20:2.5,volume_ema:5") == [
        studies.Study("ema", 20),
        studies.Study("bb", 20, 2.0),
        studies.Study("percent_b", 20, 2.5),
        studies.Study("volume_ema", 5),
    ]
