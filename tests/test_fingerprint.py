"""La huella entera de los runs que las referencias y el oráculo del grid no cubren.

Ninguna de las tres referencias ni de las 45 combinaciones del oráculo liquida, cancela por margen
o ejecuta una vela gruesa de un hueco (las del oráculo se eligieron justo por eso). Aquí van esos,
sobre precios sintéticos, con deslizamiento y funding, y cada uno con el 1m entero y con el hueco.
Qué se compara y cómo se rehace, en fingerprint.py.
"""

import dataclasses
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import pandas as pd
import pytest

import fingerprint
from cayiforge.backtest import config, runner
from test_backtest import (
    T0,
    WALK_GAP,
    Ohlc,
    exact,
    flat,
    grid_config,
    make_catalog,
    path_minutes,
    quarters_catalog,
    quarters_config,
    run_config,
    walk,
    walk_catalog,
    without_the_cap,
)
from test_grid import sweep
from test_reference_runs import REFERENCES


class Case(NamedTuple):
    """Un plan de órdenes (`Orders`) y la vela de 15m, de 01:00 a 01:15, que las atraviesa.

    El precio está en 10 000 hasta la 01:00 y, después, en el cierre de la vela.
    """

    key: str
    plan: tuple[str, ...]
    candle: Ohlc
    points: tuple[float, ...]  # por dónde pasa el precio dentro de ella, para el 1m
    leverage: float
    mode: str
    ends: str | None = None  # cómo se liquida con la vela del hueco, si se liquida
    canceled: int = 0  # las órdenes canceladas por margen al llenarse


def down(low: float) -> tuple[Ohlc, tuple[float, ...]]:
    """Una vela que baja sin parar de 10 000 a `low`, y su camino."""
    return (10_000.0, 10_000.0, low, low), (10_000.0, low)


def up(high: float) -> tuple[Ohlc, tuple[float, ...]]:
    """Una vela que sube sin parar de 10 000 a `high`, y su camino."""
    return (10_000.0, high, 10_000.0, high), (10_000.0, high)


ENDS = {False: "market", True: "backstop"}  # por `liquidation["backstop"]`
BOTH_WAYS: tuple[Ohlc, tuple[float, ...]] = (
    (10_000.0, 10_100.0, 8_950.0, 8_950.0),
    (10_000.0, 8_950.0, 10_100.0, 8_950.0),
)
TWO_BUYS = ("BUY 1.00000;BUY 1.00000 @ 9700",)
FULL_CROSS = ("BUY 15.00000;BUY 1.00000 @ 9950",)
SHARED = ("BUY 2.00000;BUY 1.50000 @ 8400;BUY 1.50000 @ 8200",)
CASES = [
    # Liquida tras llenar límites por el camino: a mercado y en el backstop, en los dos modos.
    Case("isolated-market", TWO_BUYS, *down(8_960.0), 10, "isolated", "market"),
    Case("isolated-backstop", TWO_BUYS, *down(8_900.0), 10, "isolated", "backstop"),
    Case("cross-market", FULL_CROSS, *down(9_470.0), 20, "cross", "market"),
    Case("cross-backstop", FULL_CROSS, *down(9_440.0), 20, "cross", "backstop"),
    Case("short-backstop", ("SELL 1.00000;SELL 1.00000 @ 10300",), *up(11_100.0), 10, "isolated",
         "backstop"),
    Case("jumped-open", TWO_BUYS, (9_000.0, 9_000.0, 8_950.0, 8_950.0), (9_000.0, 8_950.0), 10,
         "isolated", "market"),
    Case("two-turns", ("BUY 1.00000;SELL 1.50000 @ 10010;BUY 8.00000 @ 8970",),
         (10_000.0, 10_020.0, 8_100.0, 8_100.0), (10_000.0, 10_020.0, 8_100.0), 10, "isolated",
         "backstop"),
    # Los mismos caminos sin llegar a liquidar, y bajando primero con los dos lados llenos.
    Case("isolated-holds", TWO_BUYS, *down(9_000.0), 10, "isolated"),
    Case("both-ways", ("BUY 1.00000;BUY 7.00000 @ 9700;SELL 0.50000 @ 10050",), *BOTH_WAYS, 10,
         "isolated"),
    Case("reduce-only", ("BUY 1.00000;SELLRO 2.00000 @ 10100;BUY 3.00000 @ 9900",),
         (10_000.0, 10_200.0, 9_800.0, 10_200.0), (10_000.0, 9_800.0, 10_200.0), 5, "isolated"),
    # `marginCanceled`: en parte, y además liquidando; entera; y una denegada al enviarla.
    Case("margin-part", SHARED, *down(7_000.0), 5, "cross", canceled=1),
    Case("margin-part-liquidated", SHARED, *down(5_000.0), 5, "cross", "backstop", canceled=1),
    Case("margin-whole", ("BUY 2.60000;BUY 0.30000 @ 9000",), *down(8_900.0), 3, "cross",
         canceled=1),
    Case("margin-rejected", ("BUY 3.00000;BUY 1.00000 @ 9900",), *down(9_800.0), 1, "isolated"),
]  # fmt: skip


def with_costs(cfg: config.RunConfig, mode: str) -> config.RunConfig:
    """La misma config con el deslizamiento de verdad y el modo de margen `mode`."""
    return dataclasses.replace(
        cfg,
        account=dataclasses.replace(cfg.account, margin_mode=mode),
        venue=dataclasses.replace(cfg.venue, slippage_bps=1.5),
    )


def simulated(cfg: config.RunConfig, incubation: bool = False) -> runner.Result:
    """Simula `cfg` sin apuntarlo, como un backtest o en el modo de incubación."""
    return runner.simulate(runner.prepare(cfg, incubation), "fingerprint", T0)


@pytest.mark.parametrize("gap", [False, True], ids=["1m", "gap"])
@pytest.mark.parametrize("c", CASES, ids=lambda c: c.key)
def test_the_fingerprint_of_a_bar_through_limits(
    tmp_path: Path, c: Case, gap: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if c.key == "reduce-only":  # vende 2 con 1 comprado, y desde los stops un run así falla
        without_the_cap(monkeypatch)
    quarters = [flat(10_000.0)] * 4 + [c.candle] + [flat(c.candle[3])] * 7
    minutes = {m: flat(10_000.0 if m < 60 else c.candle[3]) for m in range(180)}
    minutes |= path_minutes(c.points)
    if gap:
        minutes = {m: ohlc for m, ohlc in minutes.items() if not 60 <= m < 75}
    path = quarters_catalog(tmp_path, quarters, minutes, funding_rate=0.0001)
    r = simulated(with_costs(quarters_config(path, c.plan, c.leverage), c.mode), gap)
    if gap:
        assert (r.liquidation and ENDS[r.liquidation["backstop"]]) == c.ends
    assert r.extra_metrics["orders_margin_canceled"] == c.canceled
    fingerprint.check(f"limits|{c.key}|{'gap' if gap else '1m'}", r)


@pytest.mark.parametrize("ends, low", [("market", 9_100.0), ("backstop", 9_000.0)])
@pytest.mark.parametrize("mode, leverage, exposure", [("cross", 11, 10), ("isolated", 10, 3)])
def test_the_fingerprint_of_a_hold_that_liquidates(
    tmp_path: Path, mode: str, leverage: float, exposure: float, ends: str, low: float
) -> None:
    path = make_catalog(tmp_path, [10_000.0, 9_500.0, 9_200.0, low, 9_500.0], 0.0001)
    r = simulated(with_costs(run_config(path, leverage, exact(exposure)), mode))
    assert r.liquidation is not None and ENDS[r.liquidation["backstop"]] == ends
    fingerprint.check(f"hold|{mode}|{ends}", r)


@pytest.mark.parametrize("coarse", [("5m", "15m"), ("15m",)], ids=["5m", "15m"])
@pytest.mark.parametrize("leverage", [3, 20], ids=["holds", "liquidates"])
def test_the_fingerprint_of_a_grid_in_a_gap(
    tmp_path: Path, leverage: float, coarse: tuple[str, ...]
) -> None:
    # Una rejilla con un hueco de 76 minutos en que el precio cae 600 y los recupera.
    one = walk(13, sd=2.0, pushes={range(140, 160): -30.0, range(160, 180): 30.0})
    path = walk_catalog(tmp_path, one, WALK_GAP, dict.fromkeys(coarse))
    r = simulated(with_costs(grid_config(path, leverage, stop_k=50.0), "isolated"), incubation=True)
    assert (r.liquidation is not None) == (leverage == 20)
    fingerprint.check(f"grid-gap|{leverage}x|{coarse[0]}", r)


def test_the_fingerprint_covers_every_run_it_should() -> None:
    # Ni uno sin fijar (las 39 del oráculo no corren en check.sh), ni restos de casos quitados.
    expected = {f"reference|{name}" for name in REFERENCES}
    expected |= {f"oracle|{c.key}" for c in sweep()}
    expected |= {f"limits|{c.key}|{bars}" for c in CASES for bars in ("1m", "gap")}
    expected |= {f"hold|{m}|{how}" for m in ("cross", "isolated") for how in ("market", "backstop")}
    expected |= {f"grid-gap|{x}x|{bars}" for x in (3, 20) for bars in ("5m", "15m")}
    assert set(fingerprint.load()["runs"]) == expected


@pytest.fixture(scope="module")
def sample(tmp_path_factory: pytest.TempPathFactory) -> runner.Result:
    """Un run con una compra a mercado, una límite llena y otra que se queda esperando."""
    low = flat(9_650.0)
    minutes = {m: flat(10_000.0) if m < 60 else low for m in range(180)}
    path = quarters_catalog(
        tmp_path_factory.mktemp("sample"), [flat(10_000.0)] * 4 + [low] * 8, minutes, 0.0001
    )
    plan = ("BUY 1.00000;BUY 1.00000 @ 9700;BUY 1.00000 @ 9000",)
    return simulated(with_costs(quarters_config(path, plan, 5), "isolated"))


type Change = Callable[[runner.Result], runner.Result]


def nudge(table: str, column: str, row: int = 0) -> Change:
    """Devuelve cómo cambiar una sola celda numérica de un run, en una millonésima."""

    def change(r: runner.Result) -> runner.Result:
        changed = getattr(r, table).copy()
        changed.loc[changed.index[row], column] += 1e-6
        return dataclasses.replace(r, **{table: changed})

    return change


def in_orders(edit: Callable[[pd.DataFrame], pd.DataFrame]) -> Change:
    """Devuelve cómo cambiar la tabla de órdenes de un run."""
    return lambda r: dataclasses.replace(r, tables=r.tables | {"orders": edit(r.tables["orders"])})


@pytest.mark.parametrize(
    ("change", "moved"),
    [
        (nudge("fills", "price"), {"fills"}),
        (nudge("fills", "commission", -1), {"fills"}),
        (lambda r: dataclasses.replace(r, fills=r.fills.iloc[::-1]), {"fills"}),
        (nudge("equity", "isolated_margin", 5), {"equity"}),  # ninguna métrica la mira
        (lambda r: dataclasses.replace(r, equity=r.equity.drop(index=5)), {"equity"}),
        (nudge("trades", "mae"), {"trades"}),
        (in_orders(lambda o: o.assign(status="FILLED")), {"orders"}),
        (in_orders(lambda o: o.drop(columns="post_only")), {"orders"}),
        (lambda r: dataclasses.replace(r, extra_metrics={}), {"metrics"}),
        # Lo que se añade no la mueve: columnas y métricas nuevas.
        (in_orders(lambda o: o.assign(note=1.0)), set()),
        (lambda r: dataclasses.replace(r, extra_metrics=r.extra_metrics | {"stops_filled": 0}),
         set()),
        # Salvo lo que solo traen algunos runs (`fingerprint.OPTIONAL`): en el que lo gana, sí.
        (in_orders(lambda o: o.assign(trigger_price=1.0, reduce_only=True, submitted_qty=1.0)),
         {"orders"}),
        (lambda r: dataclasses.replace(r, extra_metrics=r.extra_metrics | {"isolated_turns": 1}),
         {"metrics"}),
    ],
    ids=["fill-price", "commission", "fill-order", "equity-cell", "equity-row", "mae",
         "order-status", "column-gone", "metric-gone", "new-columns", "new-metric",
         "optional-columns", "optional-metric"],
)  # fmt: skip
def test_the_fingerprint_moves_with_one_cell_and_not_with_a_new_column(
    sample: runner.Result, change: Change, moved: set[str]
) -> None:
    compared = fingerprint.load()["compared"]
    before, after = fingerprint.of(sample, compared), fingerprint.of(change(sample), compared)
    assert {name for name in before if before[name] != after[name]} == moved
