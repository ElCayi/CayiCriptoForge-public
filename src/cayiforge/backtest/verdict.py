"""Juzga una incubación con las reglas selladas en su congelada: el juez, sin E/S.

Compara lo que dio la incubación (`Seen`) con su banda de referencia (las ventanas de
`band.find`) según el bloque `incubation` de la congelada (`freeze.incubation`; docs/backtest.md,
"Incubación"): suspende por debajo del p5 de la rentabilidad o con un drawdown tan hondo como el
p95 (este, también antes de tiempo), abre una revisión por encima del p95 de la rentabilidad, y da
`void` (sin veredicto) si los huecos pasan del tope, solo al final. Lo lee, lo cuenta y lo apunta
`incubate.py`; aquí solo se decide.

Solo sabe juzgar las reglas que escribe hoy `freeze`: un bloque que pida otra cosa se niega
(`Unjudgeable`), como `gaps.understood`. Juzgarlo con otras sería elegirlas después.

Fuera del hash del simulador (simulator.SIMULATOR): no mueve el resultado de ningún backtest.
"""

import math
from dataclasses import asdict, dataclass
from fractions import Fraction
from typing import Literal

import numpy as np

PASS, FAIL, REVIEW, VOID = "pass", "fail", "review", "void"
DAY_MINUTES = 1440
# Las reglas que sabe juzgar, tal como las sella `freeze.incubation`.
KNOWN = {
    "start": "next_bar_after_latest_stamp",
    "metrics": ["total_return", "max_drawdown"],
    "fail": [
        {"metric": "total_return", "below_percentile": 5, "early": False},
        {"metric": "max_drawdown", "deeper_than_percentile": 95, "early": True},
    ],
    "review": [{"metric": "total_return", "above_percentile": 95}],
    # Ver-1 = a: juzga con las reglas de Hyperliquid selladas; con las de hoy, solo se informa.
    "verdicts": {"primary": "sealed_rules", "secondary": "current_rules"},
}
KNOWN_METHODS = {
    "total_return_p5": "higher",
    "drawdown_depth_p95": "lower",
    "total_return_p95": "lower",
}
# Los de `numpy.percentile` que usan esos métodos, ya con su tipo.
METHODS: dict[str, Literal["lower", "higher"]] = {"lower": "lower", "higher": "higher"}
KNOWN_GAPS = {
    "above_max": VOID,
    "early": False,
    "void_never_passes": True,
    "fail_outranks_void": True,
}


class Unjudgeable(ValueError):
    """Las reglas selladas piden un juicio que este juez no sabe hacer."""


@dataclass(frozen=True)
class Thresholds:
    """Los umbrales que salen de la banda, con el método de percentil sellado."""

    windows: int  # cuántas ventanas tiene la banda
    total_return_p5: float
    drawdown_depth_p95: float  # profundidad: -max_drawdown, positiva
    total_return_p95: float

    def to_dict(self) -> dict:
        """Los umbrales como van en el registro."""
        return asdict(self)


@dataclass(frozen=True)
class Seen:
    """Lo que dio la incubación hasta ahora."""

    total_return: float
    max_drawdown: float  # negativo o 0, como en el registro de pruebas
    minutes: int  # los minutos contados de su ventana (`gaps.Count.minutes`); sin cuenta, 0
    gaps: int | None  # los huecos entre ellos; None si no se pudieron contar (nunca 0)
    final: bool  # la ventana entera, con los datos que llegaron tras su final


@dataclass(frozen=True)
class Verdict:
    """El veredicto, o None mientras no lo hay, con sus motivos y avisos."""

    outcome: str | None  # PASS, FAIL, REVIEW, VOID o None
    early: bool  # un suspenso antes del final (solo por el drawdown)
    reasons: tuple[str, ...]
    warnings: tuple[str, ...]
    thresholds: Thresholds


def understood(rules: dict) -> None:
    """Comprueba que el bloque `incubation` sellado pide el juicio que este juez sabe hacer.

    Las métricas, las reglas de suspenso y de revisión, qué veredicto manda (`verdicts`) y los
    métodos de percentil, iguales a los de `freeze`; una banda de tantos días como la
    incubación; la regla de huecos del mismo instrumento, con `void` solo al final y por debajo
    de un suspenso, y su tope igual a ⌊`max_share` · días · 1440⌋, en fracciones: un tope que no
    casa con los días contaría otra ventana.

    :raises Unjudgeable: si no, diciendo qué.
    """
    try:
        for key, value in KNOWN.items():
            if rules[key] != value:
                raise Unjudgeable(f"{key} = {rules[key]!r}, and this judge only knows {value!r}")
        ref, gaps, days = rules["reference"], rules["gaps"], rules["days"]
        if ref["percentile_method"] != KNOWN_METHODS:
            raise Unjudgeable(
                f"percentile_method = {ref['percentile_method']!r}, and this judge only knows "
                f"{KNOWN_METHODS!r}"
            )
        if not isinstance(days, int) or isinstance(days, bool) or days < 1 or ref["days"] != days:
            raise Unjudgeable(f"days = {days!r} and its band of {ref['days']!r}: they must match")
        for key, value in KNOWN_GAPS.items():
            if gaps[key] != value:
                raise Unjudgeable(
                    f"gaps.{key} = {gaps[key]!r}, and this judge only knows {value!r}"
                )
        if gaps["instrument"] != rules["instrument"]:
            raise Unjudgeable(
                f"the gaps are counted on {gaps['instrument']!r} and it incubates on "
                f"{rules['instrument']!r}"
            )
        top = gaps["max_gap_minutes"]
        expected = math.floor(Fraction(str(gaps["max_share"])) * days * DAY_MINUTES)
        if not isinstance(top, int) or isinstance(top, bool) or top != expected:
            raise Unjudgeable(
                f"gaps.max_gap_minutes = {top!r}, and {gaps['max_share']!r} of {days} days is "
                f"{expected}"
            )
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, Unjudgeable):
            raise
        raise Unjudgeable(f"the sealed rules are not shaped as expected: {exc!r}") from exc


def thresholds(rules: dict, windows: list[dict]) -> Thresholds:
    """Calcula los umbrales de la banda `windows` con los métodos de percentil sellados.

    Como `method` de `numpy.percentile`: entre los dos vecinos, el pesimista. Las profundidades
    son `-max_drawdown`.

    :raises ValueError: sin ventanas, o con una cifra que no es un número finito.
    """
    returns = [w["total_return"] for w in windows]
    depths = [-w["max_drawdown"] for w in windows]
    values = returns + depths
    if not windows or not all(isinstance(v, float) and math.isfinite(v) for v in values):
        raise ValueError("a band without windows, or with a figure that is not a finite number")
    method = rules["reference"]["percentile_method"]
    return Thresholds(
        windows=len(windows),
        total_return_p5=percentile(returns, 5, method["total_return_p5"]),
        drawdown_depth_p95=percentile(depths, 95, method["drawdown_depth_p95"]),
        total_return_p95=percentile(returns, 95, method["total_return_p95"]),
    )


def percentile(values: list[float], q: int, method: str) -> float:
    """El percentil `q` de `values` con el `method` de `numpy.percentile` (de `METHODS`)."""
    return float(np.percentile(values, q, method=METHODS[method]))


def judge(rules: dict, windows: list[dict], seen: Seen) -> Verdict:
    """Juzga lo visto (`seen`) contra la banda `windows` con las reglas selladas `rules`.

    - A medias, solo el drawdown suspende (`early`): si su profundidad es la del p95 o más
      honda. Lo demás espera al final; los huecos solo avisan, si van camino de pasar del tope.
    - Al final, suspende con la rentabilidad en su p5 o por debajo, o con el drawdown como a
      medias, haya los huecos que haya (`fail_outranks_void`), también sin poder contarlos. Si
      no, sin cuenta no hay veredicto; con más huecos que el tope, `void`; con la rentabilidad
      en su p95 o por encima, `review`; si no, `pass`.

    Los empates cuentan en contra (≤ y ≥): como el método de percentil, ante la duda el peor
    resultado. `void` va antes que `review`: no aprueba nunca, y una revisión puede acabar en
    aprobado.

    :param rules: el bloque `incubation` de la congelada (ya `understood`).
    :param windows: las ventanas de su banda, con `total_return` y `max_drawdown`.
    :raises ValueError: si lo visto no es un número finito, un `max_drawdown` es positivo, o si
        es final y contó otros minutos que los de la ventana entera.
    """
    if not (math.isfinite(seen.total_return) and math.isfinite(seen.max_drawdown)):
        raise ValueError(f"{seen}: the figures of the incubation are not finite numbers")
    if seen.max_drawdown > 0:  # con el signo cambiado, nunca suspendería (revisor del paso 4, m-9)
        raise ValueError(f"{seen}: a max_drawdown above 0")
    total = rules["days"] * DAY_MINUTES
    top = rules["gaps"]["max_gap_minutes"]
    if seen.final and seen.gaps is not None and seen.minutes != total:
        raise ValueError(f"a final verdict counts the {total} minutes of the window, not {seen}")
    t = thresholds(rules, windows)
    warnings: list[str] = []
    if t.total_return_p5 >= t.total_return_p95:
        warnings.append(
            f"a band of {t.windows} windows: its p5 ({t.total_return_p5:.4%}) is not below its "
            f"p95 ({t.total_return_p95:.4%}), so no total_return can pass"
        )
    depth = -seen.max_drawdown
    deep = depth >= t.drawdown_depth_p95
    deep_text = (
        f"max_drawdown {seen.max_drawdown:.4%}, as deep as its p95 or deeper "
        f"({-t.drawdown_depth_p95:.4%})"
    )
    if not seen.final:
        if deep:
            return Verdict(FAIL, True, (f"{deep_text}, before the end",), tuple(warnings), t)
        if seen.gaps is None:
            warnings.append("the gaps could not be counted")
        elif seen.gaps > top:
            warnings.append(
                f"{seen.gaps} gap minutes already, above the limit of {top}: void at the end "
                f"unless a --pull fills at least {seen.gaps - top} of them"
            )
        elif seen.gaps * total > top * seen.minutes:
            warnings.append(
                f"{seen.gaps} gap minutes in the {seen.minutes} counted so far: on course to "
                f"pass the limit of {top} in {total} (void, only at the end)"
            )
        return Verdict(None, False, (), tuple(warnings), t)
    failed = []
    if seen.total_return <= t.total_return_p5:
        failed.append(
            f"total_return {seen.total_return:.4%}, at or below its p5 ({t.total_return_p5:.4%})"
        )
    if deep:
        failed.append(deep_text)
    if failed:
        return Verdict(FAIL, False, tuple(failed), tuple(warnings), t)
    if seen.gaps is None:
        return Verdict(
            None, False, ("no verdict: the gaps could not be counted",), tuple(warnings), t
        )
    high = seen.total_return >= t.total_return_p95
    high_text = (
        f"total_return {seen.total_return:.4%}, at or above its p95 ({t.total_return_p95:.4%})"
    )
    if seen.gaps > top:
        void = f"{seen.gaps} gap minutes, above the limit of {top}: no verdict, ever"
        return Verdict(VOID, False, (void, *([high_text] if high else [])), tuple(warnings), t)
    if high:
        reason = f"{high_text}: a bug or a change of regime?"
        return Verdict(REVIEW, False, (reason,), tuple(warnings), t)
    return Verdict(PASS, False, ("inside its band",), tuple(warnings), t)
