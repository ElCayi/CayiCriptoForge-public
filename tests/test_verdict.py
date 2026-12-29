"""El juez de la incubación (backtest/verdict.py): tablas de veredictos, sin E/S."""

import copy

import pytest

from cayiforge.backtest import freeze, verdict
from cayiforge.backtest.verdict import FAIL, PASS, REVIEW, VOID, Seen

RULES = freeze.incubation({"bar": "15m", "instrument": "BTCUSDT-PERP.BINANCE"}, "0" * 64)
TOTAL = 182 * 1440
TOP = 5241  # el 2 % de 182 días, hacia abajo
# 21 ventanas: rentabilidades de -10 % a +10 % y profundidades de 1 % a 21 %. Con 21, el p5 y el
# p95 caen justo en una (la 1 y la 19, desde 0): -9 %, +9 % y una profundidad del 20 %.
BAND = [{"total_return": (k - 10) / 100, "max_drawdown": -(k + 1) / 100} for k in range(21)]


def seen(
    total_return: float = 0.0,
    max_drawdown: float = -0.05,
    gaps: int | None = 0,
    final: bool = True,
    minutes: int | None = None,
) -> Seen:
    """Lo visto en una incubación; por defecto, final, dentro de la banda y sin huecos."""
    return Seen(total_return, max_drawdown, TOTAL if minutes is None else minutes, gaps, final)


def test_the_thresholds_take_the_pessimistic_neighbour() -> None:
    t = verdict.thresholds(RULES, BAND)
    assert (t.windows, t.total_return_p5, t.total_return_p95) == (21, -0.09, 0.09)
    assert t.drawdown_depth_p95 == pytest.approx(0.20)
    # Con 10, ninguno cae en una ventana (0,45 y 8,55 desde 0): el p5 de la rentabilidad es la
    # de arriba (suspende más), el p95 la de abajo (revisa más) y la profundidad, la de abajo.
    ten = [{"total_return": k / 100, "max_drawdown": -k / 100} for k in range(10)]
    t = verdict.thresholds(RULES, ten)
    assert (t.total_return_p5, t.total_return_p95, t.drawdown_depth_p95) == (0.01, 0.08, 0.08)


@pytest.mark.parametrize(
    ("what", "outcome", "early"),
    [
        # A medias solo suspende el drawdown, también en el empate.
        (seen(final=False, minutes=1000), None, False),
        (seen(max_drawdown=-0.20, final=False, minutes=1000), FAIL, True),
        (seen(max_drawdown=-0.25, final=False, minutes=1000), FAIL, True),
        (seen(max_drawdown=-0.1999, final=False, minutes=1000), None, False),
        # La rentabilidad, nunca antes del final, por baja o por alta.
        (seen(total_return=-0.5, final=False, minutes=1000), None, False),
        (seen(total_return=0.5, final=False, minutes=1000), None, False),
        # Al final.
        (seen(), PASS, False),
        (seen(total_return=-0.09), FAIL, False),  # el empate, en contra
        (seen(total_return=-0.0899), PASS, False),
        (seen(total_return=-0.2), FAIL, False),
        (seen(max_drawdown=-0.20), FAIL, False),
        (seen(total_return=0.09), REVIEW, False),  # también en contra: revisa
        (seen(total_return=0.0899), PASS, False),
        (seen(total_return=0.5), REVIEW, False),
        # Los huecos: el tope no es pasarlo; uno más, `void`.
        (seen(gaps=TOP), PASS, False),
        (seen(gaps=TOP + 1), VOID, False),
        (seen(total_return=0.5, gaps=TOP + 1), VOID, False),  # void antes que review
        # Un suspenso pesa más que los huecos, y no los necesita contados.
        (seen(total_return=-0.2, gaps=TOP + 1), FAIL, False),
        (seen(max_drawdown=-0.3, gaps=None), FAIL, False),
        (seen(total_return=-0.2, gaps=None, minutes=0), FAIL, False),
        (seen(gaps=None), None, False),
        (seen(gaps=None, minutes=0), None, False),  # sin cuenta, sin minutos contados
        # A medias, ni con el tope pasado hay `void`.
        (seen(gaps=TOP + 100, final=False, minutes=TOTAL - 1), None, False),
    ],
)
def test_the_table_of_verdicts(what: Seen, outcome: str | None, early: bool) -> None:
    v = verdict.judge(RULES, BAND, what)
    assert (v.outcome, v.early) == (outcome, early)
    assert v.reasons or outcome is None


def test_the_reasons_say_every_rule_that_failed_and_why_there_is_no_verdict() -> None:
    both = verdict.judge(RULES, BAND, seen(total_return=-0.2, max_drawdown=-0.3))
    assert len(both.reasons) == 2 and "p5" in both.reasons[0] and "p95" in both.reasons[1]
    void = verdict.judge(RULES, BAND, seen(total_return=0.5, gaps=TOP + 1))
    assert "above the limit of 5241" in void.reasons[0] and "p95" in void.reasons[1]
    uncounted = verdict.judge(RULES, BAND, seen(gaps=None))
    assert uncounted.reasons == ("no verdict: the gaps could not be counted",)
    early = verdict.judge(RULES, BAND, seen(max_drawdown=-0.3, final=False, minutes=10))
    assert "before the end" in early.reasons[0]


@pytest.mark.parametrize(
    ("gaps", "minutes", "warning"),
    [
        (0, 1000, None),
        (19, 1000, None),  # por debajo del ritmo del tope (5241 de 262080)
        (20, 1000, "on course to pass the limit of 5241"),  # el 2 %, por encima del tope entero
        (TOP, TOTAL, None),  # contados todos (aún sin el --pull del final): justo el tope
        (TOP, TOTAL - 10, "on course"),
        (TOP + 1, TOTAL - 10, "unless a --pull fills at least 1 of them"),
        (None, 1000, "could not be counted"),
    ],
)
def test_halfway_the_gaps_only_warn(gaps: int | None, minutes: int, warning: str | None) -> None:
    v = verdict.judge(RULES, BAND, seen(gaps=gaps, final=False, minutes=minutes))
    assert v.outcome is None
    if warning is None:
        assert not v.warnings
    else:
        assert len(v.warnings) == 1 and warning in v.warnings[0]


def test_a_final_verdict_needs_the_whole_window_and_finite_figures() -> None:
    with pytest.raises(ValueError, match="counts the 262080 minutes"):
        verdict.judge(RULES, BAND, seen(minutes=TOTAL - 1))
    with pytest.raises(ValueError, match="not finite"):
        verdict.judge(RULES, BAND, seen(total_return=float("nan")))
    with pytest.raises(ValueError, match="without windows"):
        verdict.judge(RULES, [], seen())
    with pytest.raises(ValueError, match="finite"):
        verdict.judge(RULES, [{"total_return": float("inf"), "max_drawdown": -0.1}], seen())
    # Con el signo cambiado, nunca suspendería (revisor del paso 4, m-9).
    with pytest.raises(ValueError, match="a max_drawdown above 0"):
        verdict.judge(RULES, BAND, seen(max_drawdown=0.3, final=False, minutes=10))


@pytest.mark.parametrize("n", [1, 2, 3])
def test_a_band_of_very_few_windows_lets_nothing_pass(n: int) -> None:
    # Con los métodos sellados, el p5 de 3 ventanas o menos no queda por debajo de su p95: o
    # suspende, o abre revisión. Sin regla nueva: lo dice un aviso.
    few = BAND[9 : 9 + n]
    outcomes = {
        verdict.judge(RULES, few, seen(total_return=r / 1000)).outcome for r in range(-150, 150)
    }
    assert PASS not in outcomes
    assert "no total_return can pass" in verdict.judge(RULES, few, seen()).warnings[0]
    four = BAND[8:12]  # con 4 ya puede: entre la segunda y la tercera
    assert verdict.judge(RULES, four, seen(total_return=-0.005)).outcome == PASS


def test_a_band_that_never_trades_fails_a_strategy_that_never_trades() -> None:
    zeros = [{"total_return": 0.0, "max_drawdown": 0.0}] * 30
    assert verdict.judge(RULES, zeros, seen(total_return=0.0, max_drawdown=0.0)).outcome == FAIL
    # Y a medias, por el drawdown: 0 es tan hondo como su p95.
    halfway = seen(total_return=0.0, max_drawdown=0.0, final=False, minutes=10)
    assert verdict.judge(RULES, zeros, halfway).early


@pytest.mark.parametrize("bar", ["15m", "4h", "1h"])
def test_it_understands_the_rules_freeze_seals(bar: str) -> None:
    verdict.understood(freeze.incubation({"bar": bar, "instrument": "X"}, "0" * 64))


def changed(path: tuple, value: object) -> dict:
    """Las reglas de `RULES` con el valor en `path` cambiado (o quitado, con `...`)."""
    rules = copy.deepcopy(RULES)
    *parents, last = path
    node = rules
    for key in parents:
        node = node[key]
    if value is ...:
        del node[last]
    else:
        node[last] = value
    return rules


@pytest.mark.parametrize(
    ("path", "value", "says"),
    [
        (("metrics",), ["total_return"], "metrics"),
        (("fail", 0, "early"), True, "fail"),
        (("fail", 1, "deeper_than_percentile"), 90, "fail"),
        (("review",), [], "review"),
        # Ver-1 = a: el veredicto que manda es el de las reglas selladas, y va escrito antes.
        (("verdicts", "primary"), "current_rules", "verdicts"),
        (("verdicts",), ..., "not shaped"),
        (("start",), "now", "start"),
        (("reference", "percentile_method", "total_return_p5"), "linear", "percentile_method"),
        (("reference", "days"), 90, "days"),
        (("days",), 90, "days"),
        (("gaps", "early"), True, "gaps.early"),
        (("gaps", "above_max"), "fail", "gaps.above_max"),
        (("gaps", "fail_outranks_void"), False, "fail_outranks_void"),
        (("gaps", "max_gap_minutes"), TOP + 1, "max_gap_minutes"),
        (("gaps", "max_gap_minutes"), float(TOP), "max_gap_minutes"),
        (("gaps", "instrument"), "OTHER", "counted on"),
        (("gaps",), ..., "not shaped"),
    ],
)
def test_it_refuses_rules_it_does_not_know(path: tuple, value: object, says: str) -> None:
    with pytest.raises(verdict.Unjudgeable, match=says):
        verdict.understood(changed(path, value))
