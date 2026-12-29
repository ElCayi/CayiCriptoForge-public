"""El grid neutral contra un oráculo en pandas, escrito aparte, sobre meses reales de BTCUSDT.

El oráculo no usa Nautilus: recorre las barras de 1m con las reglas que documenta
docs/backtest.md (cada barra son los ticks apertura, máximo, mínimo y cierre; una límite se llena
si un tick la atraviesa; las órdenes nuevas se procesan al cierre de la barra y se rechazan si
cruzarían con él) y las del grid. Si los dos dan los mismos fills, el simulador hace lo que
decimos que hace.

El oráculo llena toda límite atravesada, como Hyperliquid, y el simulador también: Nautilus 1.231
solo no lo hace cuando un tick atraviesa varias del mismo lado, y el modelo de llenado del venue
lo arregla (`test_a_bar_through_four_buys_fills_all_four`).
"""

import dataclasses
import pickle
import re
from collections.abc import Sequence
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import pandas as pd
import pytest
from nautilus_trader.model.data import BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.persistence.catalog import ParquetDataCatalog

import fingerprint
from cayiforge.backtest import config, grid_pnl, margin, metric_help, metrics, runner, venue
from cayiforge.backtest.exchange_rules import hl_price
from cayiforge.data.bars import MissingBars
from cayiforge.strategies import grid_neutral
from cayiforge.strategies.grid_neutral import (
    GridNeutral,
    GridNeutralConfig,
    levels_prices,
    resolve_params,
)
from test_backtest import GRID, T0, make_catalog, ohlc_catalog, run_config

CATALOG = Path(__file__).resolve().parents[1] / "data" / "catalog"
BARS = "BTCUSDT-PERP.BINANCE-1-MINUTE-LAST-EXTERNAL"

needs_catalog = pytest.mark.skipif(
    not (CATALOG / "data" / "bar" / BARS).exists(), reason="sin catálogo local de BTCUSDT"
)


def grid_config(start: str, end: str) -> config.RunConfig:
    return config.from_dict(
        {
            "name": "grid-oracle",
            "family": "grid-oracle",
            "data": {"instrument": "BTCUSDT-PERP.BINANCE", "bar": "1m", "start": start,
                     "end": end, "catalog": str(CATALOG)},
            "account": {"capital": 1000.0, "leverage": 3, "margin_mode": "isolated"},
            "strategy": {"path": "cayiforge.strategies.grid_neutral:GridNeutral",
                         "params": {"levels": 20, "range_days": 30, "stop_k": 1.0}},
        }
    )  # fmt: skip


def oracle(
    bars: pd.DataFrame, prices: list[float], qty: float, lower: float, upper: float, stop_k: float
) -> list:
    """Reproduce los fills del grid: (instante, lado, precio, cantidad, tipo)."""
    levels, step = len(prices), (upper - lower) / (len(prices) - 1)
    fills, active, pending, orders = [], {}, {}, set()
    position, last, stopped = 0.0, None, False

    def place(level: int, side: str, close: float, queue: list) -> None:
        if (prices[level] >= close) if side == "BUY" else (prices[level] <= close):
            pending[level] = side
        else:
            submit(level, side, queue)

    def submit(level: int, side: str, queue: list) -> None:
        pending.pop(level, None)
        if level not in orders:
            orders.add(level)
            queue.append((level, side))

    for i, bar in enumerate(map(MinuteBar._make, bars.itertuples(index=False))):
        queue = []  # órdenes enviadas en esta barra: el exchange las ve al cierre
        if i == 0:
            empty = min(range(levels), key=lambda j: abs(prices[j] - bar.close))
            for j in range(levels):
                if j != empty:
                    place(j, "BUY" if j < empty else "SELL", bar.close, queue)
        elif not stopped:
            ticks, current = [], last
            for price, moves in (
                (bar.open, lambda p, c: p != c),
                (bar.high, lambda p, c: p > c),
                (bar.low, lambda p, c: p < c),
                (bar.close, lambda p, c: p != c),
            ):
                if moves(price, current):
                    ticks.append(price)
                    current = price
            for t in ticks:
                # El precio atraviesa los niveles en orden: al bajar, las compras de arriba abajo;
                # al subir, las ventas de abajo arriba.
                crossing = sorted(active.items(), key=lambda a: -a[0] if a[1] == "BUY" else a[0])
                for level, side in crossing:
                    if (side == "BUY" and t < prices[level]) or (
                        side == "SELL" and t > prices[level]
                    ):
                        del active[level]
                        orders.discard(level)
                        fills.append((bar.ts, side, prices[level], qty, "LIMIT"))
                        position += qty if side == "BUY" else -qty
                        nxt = level + 1 if side == "BUY" else level - 1
                        if 0 <= nxt < levels:
                            submit(nxt, "SELL" if side == "BUY" else "BUY", queue)
            # La estrategia ve la barra: stop o reintento de lo pendiente.
            if not lower - stop_k * step <= bar.close <= upper + stop_k * step:
                stopped = True
                if round(position, 9):
                    side = "SELL" if position > 0 else "BUY"
                    fills.append((bar.ts, side, bar.close, abs(position), "MARKET"))
                    position = 0.0
                queue, active = [], {}
            else:
                for level, side in sorted(pending.items()):
                    place(level, side, bar.close, queue)
        # El exchange procesa lo enviado contra el cierre: post-only que cruzaría, rechazada.
        for level, side in queue:
            crosses = (
                (prices[level] >= bar.close) if side == "BUY" else (prices[level] <= bar.close)
            )
            if crosses:
                orders.discard(level)
                pending[level] = side
            else:
                active[level] = side
        last = bar.close
    if not stopped and round(position, 9):  # al acabar, la estrategia cierra a mercado
        side = "SELL" if position > 0 else "BUY"
        fills.append((bars.ts.iloc[-1], side, bars.close.iloc[-1], abs(position), "MARKET"))
    return fills


class MinuteBar(NamedTuple):
    """Una fila de `minute_bars`, con sus tipos (itertuples no los conserva)."""

    ts: pd.Timestamp
    open: float
    high: float
    low: float
    close: float


def minute_bars(start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Lee del catálogo las barras de 1m de BTCUSDT que cierran en [start, end) (`bars_of`)."""
    return bars_of("BTCUSDT-PERP.BINANCE", "1m", start, end)


@needs_catalog
@pytest.mark.parametrize(
    "start, end, stops",
    [("2024-09-01", "2024-10-01", False), ("2024-08-01", "2024-09-01", True)],
)
def test_grid_fills_match_the_oracle(start: str, end: str, stops: bool) -> None:
    r = runner.run(grid_config(start, end))
    m = r.extra_metrics
    assert m["grid_stopped"] == stops

    # El oráculo prepara el grid por su cuenta, desde las barras: rango de los 30 días previos,
    # niveles a 5 cifras significativas y tamaño al lote de 0.00001 por debajo.
    begin, finish = pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC")
    before = minute_bars(begin - pd.Timedelta(days=30), begin)
    lower, upper = float(before.low.min()), float(before.high.max())
    step = (upper - lower) / 19
    prices = [float(f"{lower + i * step:.5g}") for i in range(20)]
    lots = Decimal(repr(1000.0 * 3 / 20 / ((lower + upper) / 2))) * 100_000
    qty = float(lots.to_integral_value(rounding=ROUND_DOWN) / 100_000)
    assert list(r.tables["levels"].price) == pytest.approx(prices)  # coinciden con el run
    assert m["grid_qty"] == qty

    expected = oracle(minute_bars(begin, finish), prices, qty, lower, upper, stop_k=1.0)
    got = [
        (f.ts_event, f.order_side, f.price, f.quantity, f.order_type) for f in r.fills.itertuples()
    ]

    def rounded(fills: list) -> list:
        return sorted((t, s, round(p, 2), round(q, 5), k) for t, s, p, q, k in fills)

    assert len(expected) > 30
    assert rounded(got) == rounded(expected)
    # Ciclos cerrados: los fills límite que reducen |posición|, contados sobre el oráculo.
    position, closing = 0.0, 0
    for _, side, _, qty, kind in sorted(expected):
        if kind == "LIMIT":
            signed = qty if side == "BUY" else -qty
            closing += position * signed < 0
            position = round(position + signed, 9)
    assert m["grid_round_trips"] == closing

    # El reparto en Grid profit e Inventory PnL cuadra con el Net PnL del run, y el cierre del stop
    # va al inventario, nunca a un ciclo.
    computed = metrics.compute(r.equity, r.trades, r.funding, 1000.0, 3, r.liquidation)
    split = grid_pnl.breakdown(
        fills=r.fills, orders=r.tables["orders"], levels=r.tables["levels"], equity=r.equity,
        funding=r.funding, metrics=computed | m, liquidation=r.liquidation, isolated=True,
    )  # fmt: skip
    assert split.check == "ok"
    assert set(split.lots.exit) == {"stop" if stops else "end of data"}
    assert split.filo_cycles == m["grid_round_trips"]


def small_grid(
    tmp_path: Path, rows: Sequence[tuple[float, float, float, float]]
) -> config.RunConfig:
    """La config de un GridNeutral de 9 000 a 10 000 en 5 niveles, a 3x, sobre velas de 1 hora."""
    cfg = run_config(ohlc_catalog(tmp_path / "catalog", rows), 3, 1)
    params = {"lower": 9_000.0, "upper": 10_000.0, "levels": 5, "budget": 10_000.0,
              "leverage": 3.0, "stop_k": 100.0}  # fmt: skip
    return dataclasses.replace(
        cfg, strategy=config.Strategy("cayiforge.strategies.grid_neutral:GridNeutral", params)
    )


def grid_run(tmp_path: Path, rows: Sequence[tuple[float, float, float, float]]) -> runner.Result:
    """Ejecuta ese grid (`small_grid`) sobre unas velas de 1 hora."""
    return runner.run(small_grid(tmp_path, rows))


def simulated(cfg: config.RunConfig, snapshot: bool) -> runner.Result:
    """Simula `cfg` sin apuntarlo, con la foto de su última barra o sin ella."""
    return runner.simulate(runner.prepare(cfg), "photo", pd.Timestamp.now(tz="UTC"), snapshot)


def same_result(a: runner.Result, b: runner.Result) -> None:
    """Comprueba que dos runs dieron lo mismo: sus tablas, su liquidación y sus cifras."""
    for name in ("equity", "fills", "trades", "funding"):
        pd.testing.assert_frame_equal(getattr(a, name), getattr(b, name))
    assert a.tables.keys() == b.tables.keys()
    for name in a.tables:
        pd.testing.assert_frame_equal(a.tables[name], b.tables[name])
    assert a.liquidation == b.liquidation and a.extra_metrics == b.extra_metrics
    assert a.warnings == b.warnings and a.data_read_sha256 == b.data_read_sha256


# Dos compras del grid se llenan en la segunda vela (9 750 y 9 500) y el precio se queda en 9 600.
TWO_BUYS = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 9_490, 9_600), (9_600,) * 4]


@pytest.mark.parametrize("mode", ["cross", "isolated"])
def test_the_snapshot_keeps_the_open_orders_and_the_position_of_the_last_bar(
    tmp_path: Path, mode: str
) -> None:
    # Adenda de la tanda B (Mejora Continua, run 48, §3 ii): para seguir una estrategia que no
    # ha terminado (el bot de papel) hace falta lo que estaba vivo a la última barra. Un run
    # normal acaba con `on_stop`, que cancela las órdenes y cierra la posición.
    cfg = small_grid(tmp_path, TWO_BUYS)
    cfg = dataclasses.replace(cfg, account=dataclasses.replace(cfg.account, margin_mode=mode))
    r = simulated(cfg, snapshot=True)
    photo, qty = r.snapshot, 0.63157
    assert photo is not None and photo.ts == pd.Timestamp("2026-01-01 03:00", tz="UTC")
    assert photo.orders == (
        runner.OpenOrder("BUY", 9_000.0, qty),
        runner.OpenOrder("BUY", 9_250.0, qty),
        runner.OpenOrder("SELL", 9_750.0, qty),
        runner.OpenOrder("SELL", 10_000.0, qty),
    )
    # La posición de las dos compras, con el precio de liquidación de la curva. La vela
    # anterior cerró al mismo precio y sin funding: su fila es la de la foto.
    before, after = r.equity.iloc[-2], r.equity.iloc[-1]
    position = photo.position
    assert position is not None and (position.side, position.avg_px) == ("LONG", 9_625.0)
    assert position.qty == pytest.approx(2 * qty)
    assert position.liq_price == pytest.approx(before.liq_price)
    assert photo.equity == pytest.approx(before.equity)
    # Y lo que respalda la posición (revisor de la tanda B, M-2): el saldo y, en isolated, su
    # margen aislado, con el cierre de la barra. Con eso basta para rehacer su liquidación con
    # la regla del simulador, que es de donde parte la liquidación proyectada del papel.
    assert (photo.price, photo.balance) == (9_600.0, pytest.approx(before.balance))
    assert position.isolated_margin == pytest.approx(before.isolated_margin)
    assert (position.isolated_margin > 0) == (mode == "isolated")
    collateral = position.isolated_margin if mode == "isolated" else photo.balance
    assert position.liq_price == pytest.approx(
        margin.margin_call_price(
            collateral, position.qty, position.avg_px, cfg.rules.maintenance_margin
        )
    )
    # El resultado solo trae lo de después de parar: sin posición ni margen aislado, con lo que
    # costó cerrarla (otro saldo), y las órdenes de la foto, canceladas. La fila de la foto, a
    # esa misma hora, ya no está en la curva.
    assert after.ts == photo.ts and after.position == 0 and after.equity < photo.equity
    assert after.isolated_margin == 0 and after.balance != pytest.approx(photo.balance)
    orders = r.tables["orders"]
    assert sorted(orders[orders.status == "CANCELED"].price) == [o.price for o in photo.orders]


def test_a_run_gives_the_same_with_and_without_its_snapshot(tmp_path: Path) -> None:
    cfg = small_grid(tmp_path, TWO_BUYS)
    plain = simulated(cfg, snapshot=False)
    assert plain.snapshot is None
    same_result(plain, simulated(cfg, snapshot=True))
    # Un backtest apuntado nunca la pide.
    assert runner.run(cfg).snapshot is None


def test_a_liquidated_run_gives_its_snapshot_instead_of_failing(tmp_path: Path) -> None:
    # En streaming, Nautilus 1.231 relanza el AccountError con que el módulo para el motor al
    # liquidar: sin recogerlo, un papel liquidado saldría como un error y no con su liquidación.
    rows = [(10_000,) * 4, (10_000, 10_000, 9_000, 9_000), (9_000,) * 4]
    cfg = run_config(ohlc_catalog(tmp_path / "catalog", rows), 30, 30)
    plain, photo = simulated(cfg, snapshot=False), simulated(cfg, snapshot=True)
    liquidation = plain.liquidation
    assert liquidation is not None
    same_result(plain, photo)
    # Tras la liquidación no queda nada abierto: la equity que dejó, y ni posición ni órdenes.
    equity = liquidation["equity"]
    assert photo.snapshot == runner.Snapshot(
        pd.Timestamp(liquidation["ts"], tz="UTC"), liquidation["price"], equity, equity, None, ()
    )


@pytest.mark.parametrize("close", [9_900.0, 9_000.0], ids=["rebound", "fall"])
def test_a_bar_through_four_buys_fills_all_four(tmp_path: Path, close: float) -> None:
    # Una vela que atraviesa las cuatro compras de la rejilla (9 750 a 9 000, mínimo 8 990) las
    # llena todas en ella, como Hyperliquid, rebote o no. Nautilus 1.231 solo,
    # con su lógica de siempre, llena una con rebote y tres con caída (abajo).
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 8_990, close), (close,) * 4]
    r = grid_run(tmp_path, rows)
    bar = pd.Timestamp("2026-01-01 02:00", tz="UTC")
    at_bar = r.fills[(r.fills.ts_event == bar) & (r.fills.order_type == "LIMIT")]
    assert list(at_bar.price) == [9_750.0, 9_500.0, 9_250.0, 9_000.0]
    assert set(at_bar.liquidity_side) == {"MAKER"}
    assert r.extra_metrics["limits_skipped"] == 0
    assert "limits_skipped" not in {w["code"] for w in r.warnings}


@pytest.mark.parametrize(
    "close, filled, skipped",
    [(9_900.0, [9_750.0], 3), (9_000.0, [9_250.0, 9_500.0, 9_750.0], 2)],
    ids=["rebound", "fall"],
)
def test_without_the_fill_model_nautilus_skips_crossed_limits_and_the_watch_sees_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, close: float, filled: list[float], skipped: int
) -> None:
    # Caracterización de Nautilus 1.231 (Mejora Continua, run 21) y del vigía `limits_skipped`.
    # Con su lógica de siempre (el modelo de llenado devolviendo None), la misma vela llena una
    # de las cuatro con rebote y tres con caída. El run lo mide y lo avisa, sin fallar. En la
    # caída, la de 9 250 cuenta aunque acabe llena: la barra la dejó abierta, y se llenó después,
    # al cierre, cuando la estrategia envió sus ventas y el motor volvió a mirar las órdenes. Si
    # un Nautilus nuevo las llena todas solo, este test falla: el gancho quizá sobre
    # (docs/nautilus-2.md).
    monkeypatch.setattr(
        venue.MarginFillModel, "get_orderbook_for_fill_simulation", lambda *args: None
    )
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 8_990, close), (close,) * 4]
    r = grid_run(tmp_path, rows)
    bar = pd.Timestamp("2026-01-01 02:00", tz="UTC")
    at_bar = r.fills[(r.fills.ts_event == bar) & (r.fills.order_type == "LIMIT")]
    assert sorted(at_bar.price) == filled
    assert r.extra_metrics["limits_skipped"] == skipped
    (warning,) = [w for w in r.warnings if w["code"] == "limits_skipped"]
    assert warning["text"].startswith(f"{skipped} limit orders crossed")


def test_a_grid_without_crossed_limits_skips_none(tmp_path: Path) -> None:
    # Una vela que baja hasta 9 250 y cierra en 9 400 atraviesa las compras de 9 750 y 9 500, y se
    # llenan las dos. La de 9 250 solo la toca, sin atravesarla: no se llena ni cuenta.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 9_250, 9_400), (9_400,) * 4]
    r = grid_run(tmp_path, rows)
    assert sorted(r.fills[r.fills.order_type == "LIMIT"].price) == [9_500.0, 9_750.0]
    assert r.extra_metrics["limits_skipped"] == 0
    assert "limits_skipped" not in {w["code"] for w in r.warnings}


@pytest.mark.parametrize(
    "params, error",
    [
        ({"levels": 2, "lower": 1.0, "upper": 2.0}, "levels"),
        ({"lower": 2.0, "upper": 1.0}, "range"),
        ({"lower": 1.0, "upper": 2.0, "stop_k": -1.0}, "stop_k"),
    ],
)
def test_grid_config_is_validated(params: dict, error: str) -> None:
    iid = InstrumentId.from_str("BTCUSDT-PERP.BINANCE")
    bar_type = BarType.from_str(f"{iid}-1-MINUTE-LAST-EXTERNAL")
    with pytest.raises(ValueError, match=error):
        GridNeutralConfig(instrument_id=iid, bar_type=bar_type, **params)


def test_grid_levels_must_reach_the_minimum_order() -> None:
    # 70 · 3 / 20 = 10.5 USDC por nivel al precio medio (55 000): 0.00019 BTC tras redondear al
    # lote, que en el nivel más bajo (50 000) son 9.5 USDC, por debajo de los 10 de Hyperliquid.
    cfg = grid_config("2024-09-01", "2024-10-01")
    cfg = dataclasses.replace(cfg, account=dataclasses.replace(cfg.account, capital=70.0))
    params = {"levels": 20, "lower": 50_000.0, "upper": 60_000.0}
    with pytest.raises(ValueError, match="9.50 USDC"):
        # Sin catálogo: el error salta antes de leer barras.
        resolve_params(params, cfg, catalog=None)  # pyright: ignore[reportArgumentType]


def test_levels_follow_the_hyperliquid_price_rule() -> None:
    assert hl_price(64_791.0499) == 64_791  # 5 cifras significativas: enteros
    assert hl_price(123_456.7) == 123_460
    assert hl_price(9_876.54) == 9_876.5  # y como mucho un decimal
    assert levels_prices(50_000.0, 60_000.0, 4) == [50_000, 53_333, 56_667, 60_000]


def test_a_bad_grid_config_fails_before_loading_data() -> None:
    cfg = grid_config("2024-09-01", "2024-10-01")
    bad = dataclasses.replace(
        cfg.strategy, params={"levels": 2, "lower": 50_000.0, "upper": 60_000.0}
    )
    cfg = dataclasses.replace(cfg, strategy=bad, data=dataclasses.replace(cfg.data, catalog="/x"))
    with pytest.raises(ValueError, match="levels"):
        runner.run(cfg)  # el catálogo no existe: falla antes, en la config


class FakeCatalog:
    """Un catálogo que solo sabe dar barras con máximo y mínimo, para resolve_params."""

    def bars(self, bar_types: list[str], start: pd.Timestamp, end: pd.Timestamp) -> list:
        price = SimpleNamespace(as_double=lambda: 60_000.0)
        low = SimpleNamespace(as_double=lambda: 50_000.0)
        # Todas las de 1m del periodo (el grid de `grid_config`): cubre los días enteros.
        closes = pd.date_range(start, end, freq="1min", inclusive="left")
        return [SimpleNamespace(ts_init=t.value, high=price, low=low) for t in closes]


def test_grid_defaults_apply_when_params_leave_them_out() -> None:
    cfg = grid_config("2024-09-01", "2024-10-01")
    # FakeCatalog no es un ParquetDataCatalog, pero tiene lo único que usa (`bars`). Sin levels ni
    # range_days: los valores por defecto.
    p = resolve_params({}, cfg, FakeCatalog())  # pyright: ignore[reportArgumentType]
    assert (p["lower"], p["upper"]) == (50_000.0, 60_000.0)


def grid_from(catalog: str, start: pd.Timestamp, range_days: int) -> config.RunConfig:
    """La config de un grid que saca su rango de los `range_days` días previos a `start`."""
    cfg = run_config(catalog, 3, 1)
    data = dataclasses.replace(
        cfg.data, start=start.isoformat(), end=(start + pd.Timedelta(days=1)).isoformat()
    )
    params = {"levels": 5, "range_days": range_days, "stop_k": 1.0}
    return dataclasses.replace(cfg, data=data, strategy=config.Strategy(GRID, params))


def test_the_grid_takes_its_range_only_from_its_whole_range_days(tmp_path: Path) -> None:
    # Barras de 1h desde T0: la primera cierra a T0 + 1h, un intervalo después de T0 + 2d − 2 días,
    # la tolerancia.
    closes = [10_000.0 + 10 * hour for hour in range(24 * 4)]
    catalog = make_catalog(tmp_path / "catalog", closes)
    parquet = ParquetDataCatalog(catalog)
    whole = grid_from(catalog, T0 + pd.Timedelta(days=2), 2)
    p = resolve_params(whole.strategy.params, whole, parquet)
    # Las 47 con cierre antes de T0 + 2d: la primera abre en 10 000 y la última cierra en 10 460.
    assert (p["lower"], p["upper"]) == (10_000.0, 10_460.0)
    assert runner.prepare(whole).cfg.strategy.params["lower"] == 10_000.0
    # Una hora antes, o un día más de rango, ya no le llegan: no saca el rango de menos días.
    for cfg, have in [
        (grid_from(catalog, T0 + pd.Timedelta(hours=47), 2), "1 days 22:00:00"),
        (grid_from(catalog, T0 + pd.Timedelta(days=2), 3), "1 days 23:00:00"),
    ]:
        asked = cfg.strategy.params["range_days"]
        first = re.escape(str(T0 + pd.Timedelta(hours=1)))
        with pytest.raises(
            MissingBars,
            match=f"from the {asked} days before .*only {have} of .*first closes at {first}\\)$",
        ):
            resolve_params(cfg.strategy.params, cfg, parquet)
        # El runner lo lanza como su `MissingData` (la estrategia no puede importarlo): le faltan
        # datos, como a la banda; y de antes de `start`, que esperar no trae.
        with pytest.raises(runner.MissingData, match=f"only {have}") as missing:
            runner.prepare(cfg)
        assert isinstance(missing.value.__cause__, MissingBars) and missing.value.before_start
    with pytest.raises(MissingBars, match="no .* bars in the 2 days before"):
        resolve_params({"range_days": 2}, grid_from(catalog, T0, 2), parquet)


def test_the_grid_wants_its_first_and_last_bar_and_almost_all_in_between(tmp_path: Path) -> None:
    # Revisor de Inc-9 e Inc-7, m-1: no basta con la primera. Barras de 1h y `range_days` 2
    # antes de T0 + 3d: de las 47 que cierran entre T0 + 1d y T0 + 3d (de T0 + 25h a T0 + 71h;
    # la de T0 + 1d cuenta si está, pero no se exige), tienen que estar la primera, la última y
    # todas salvo un `max_unwatched_share` de ellas.
    start = T0 + pd.Timedelta(days=3)
    hour = pd.Timedelta(hours=1)
    whole = make_catalog(tmp_path / "whole", [10_000.0 + h for h in range(72)])
    cfg = grid_from(whole, start, 2)
    p = resolve_params(cfg.strategy.params, cfg, ParquetDataCatalog(whole))
    # De la que cierra en T0 + 1d (abre en 10 022) a la de T0 + 71h (cierra en 10 070).
    assert (p["lower"], p["upper"]) == (10_022.0, 10_070.0)
    # Sin la que cierra en T0 + 41h, en medio: 1 de 47 es un 2,13 %. Y sin las 2 últimas (con la
    # regla de antes las dos arrancaban, con el rango de menos barras).
    middle = make_catalog(tmp_path / "middle", [10_000.0 + h for h in range(40)])
    make_catalog(tmp_path / "middle", [10_041.0 + h for h in range(31)], None, start=T0 + 41 * hour)
    tail = make_catalog(tmp_path / "tail", [10_000.0 + h for h in range(69)])
    for path, why in [
        (middle, "1 of the 47 .* are missing, more than max_unwatched_share (1.00%)"),
        (tail, f"bars stop at {T0 + 69 * hour}: the last one must close at {T0 + 71 * hour}"),
    ]:
        cfg = grid_from(path, start, 2)
        with pytest.raises(MissingBars, match=re.escape(why).replace(r"\.\*", ".*")):
            resolve_params(cfg.strategy.params, cfg, ParquetDataCatalog(path))
        with pytest.raises(runner.MissingData, match="the grid takes its range") as missing:
            runner.prepare(cfg)
        assert missing.value.before_start
    # Con un 3 % tolerado, el hueco de en medio no lo impide.
    cfg = grid_from(middle, start, 2)
    lenient = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, max_unwatched_share=0.03))
    p = resolve_params(lenient.strategy.params, lenient, ParquetDataCatalog(middle))
    assert (p["lower"], p["upper"]) == (10_022.0, 10_070.0)


def test_only_the_bars_before_start_are_missing_before_start(tmp_path: Path) -> None:
    # Lo que espera una incubación: la falta de barras de antes de `start`, que no se arregla
    # esperando, lo dice (`before_start`); la de barras del run, que sí, no. Las dos son el
    # mismo tipo, el que apuntan el registro y la banda.
    path = make_catalog(tmp_path / "catalog", [10_000.0 + h for h in range(48)])
    with pytest.raises(runner.MissingData) as before:
        runner.prepare(grid_from(path, T0 + pd.Timedelta(hours=12), 2))
    later = grid_from(path, T0 + pd.Timedelta(days=5), 2)
    fixed = dataclasses.replace(
        later.strategy, params=later.strategy.params | {"lower": 9_000.0, "upper": 11_000.0}
    )
    with pytest.raises(runner.MissingData) as missing:
        runner.prepare(dataclasses.replace(later, strategy=fixed))
    assert type(before.value) is type(missing.value) is runner.MissingData
    assert (before.value.before_start, missing.value.before_start) == (True, False)
    # Y lo conserva al pasar de un proceso a otro (un barrido en paralelo).
    assert pickle.loads(pickle.dumps(before.value)).before_start


@pytest.mark.parametrize("days", [0, -3, 0.5, 7.0, "7", True, None, float("nan")])
def test_a_range_days_that_is_not_a_positive_whole_number_is_an_error(days: object) -> None:
    # Revisor de Inc-9 e Inc-7, m-2: es un parámetro mal puesto, no falta de datos. Un
    # `ValueError` a secas, antes de leer el catálogo.
    cfg = grid_from("unused", T0 + pd.Timedelta(days=3), 2)
    params = cfg.strategy.params | {"range_days": days}
    with pytest.raises(ValueError, match="range_days must be a positive whole number") as error:
        # Sin catálogo (None no es un ParquetDataCatalog): el error salta antes de leerlo.
        resolve_params(params, cfg, catalog=None)  # pyright: ignore[reportArgumentType]
    assert type(error.value) is ValueError


def test_a_grid_with_its_range_fixed_does_not_look_at_the_days_before(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path / "catalog", [10_000.0 + 10 * hour for hour in range(24)])
    cfg = grid_from(catalog, T0 + pd.Timedelta(hours=1), 30)
    fixed = cfg.strategy.params | {"lower": 9_000.0, "upper": 11_000.0}
    # Sin catálogo (None no es un ParquetDataCatalog): con el rango fijo no lo lee, y si lo
    # leyera, fallaría.
    p = resolve_params(fixed, cfg, catalog=None)  # pyright: ignore[reportArgumentType]
    assert (p["lower"], p["upper"], p["range_days"]) == (9_000.0, 11_000.0, 30)


def rejection(order_id: str, due_post_only: bool) -> SimpleNamespace:
    return SimpleNamespace(
        client_order_id=order_id, due_post_only=due_post_only, reason="x", ts_event=1
    )


def unit_grid() -> GridNeutral:
    """Un grid sin motor, para probar sus métodos uno a uno."""
    iid = InstrumentId.from_str("BTCUSDT-PERP.BINANCE")
    return GridNeutral(
        GridNeutralConfig(
            instrument_id=iid, bar_type=BarType.from_str(f"{iid}-1-MINUTE-LAST-EXTERNAL"),
            lower=50_000.0, upper=60_000.0, budget=1000.0, leverage=3.0,
        )
    )  # fmt: skip


def test_only_post_only_rejections_are_retried() -> None:
    grid = unit_grid()
    stops = []
    grid.stop_grid = lambda ts, reason="": stops.append(reason)  # sin motor no puede cancelar
    for level, oid in enumerate(["O-1", "O-2", "O-3"]):
        grid.orders[level], grid.level_of[oid], grid.side_of[oid] = oid, level, OrderSide.BUY

    grid.on_order_rejected(rejection("O-1", due_post_only=True))
    assert grid.pending == {0: OrderSide.BUY} and not stops  # se reintentará
    grid.on_order_canceled(SimpleNamespace(client_order_id="O-2"))
    assert 1 not in grid.orders and grid.pending[1] == OrderSide.BUY  # nivel libre, reintento
    grid.on_order_rejected(rejection("O-3", due_post_only=False))
    assert stops == ["order rejected: x"] and 2 not in grid.orders


def test_levels_are_stored_without_float_noise() -> None:
    grid = unit_grid()
    grid.prices = [Price.from_str("58998.9"), Price.from_str("64791.1")]
    assert grid.prices[0].as_double() != 58998.9  # 58998.899999999994
    assert list(grid.report_tables()["levels"].price) == [58998.9, 64791.1]


def test_every_stop_reason_is_explained() -> None:
    codes = {grid_neutral.OUT_OF_RANGE, grid_neutral.ORDER_REJECTED, grid_neutral.ORDER_DENIED}
    # Y el de la SmaCross al girar (test_margin.py), sin importarla aquí: una estrategia
    # importada antes de tomar su hash deja sus runs sin poder apuntarse.
    assert codes | {"close not filled"} == set(metric_help.STOP_REASONS)


# --- La rejilla aguanta fills del mismo instante en cualquier orden (Lim-2) ----------------------


def overflow_grid_run(
    tmp_path: Path, rows: Sequence[tuple[float, float, float, float]]
) -> runner.Result:
    """Ejecuta GridNeutral de 61 650 a 61 950 en 4 niveles, a 3x, sobre unas velas de 1 hora.

    Sus compras de 61 750 y 61 850 quedan a los dos lados de 61 796,59, un precio en que la
    clave de orden del matching de Nautilus 1.231 se desborda (docs/backtest.md, "Órdenes límite
    y grid"): en una vela que cruce las dos, el motor va primero a por la de abajo, y sin
    `venue.fill_earlier` entrega sus fills al revés.
    """
    cfg = run_config(ohlc_catalog(tmp_path / "catalog", rows), 3, 1)
    params = {"lower": 61_650.0, "upper": 61_950.0, "levels": 4, "budget": 10_000.0,
              "leverage": 3.0, "stop_k": 100.0}  # fmt: skip
    cfg = dataclasses.replace(
        cfg, strategy=config.Strategy("cayiforge.strategies.grid_neutral:GridNeutral", params)
    )
    return runner.run(cfg)


@pytest.mark.parametrize("in_price_order", [True, False])
def test_an_answer_waits_for_the_fill_of_the_same_side_that_still_holds_its_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_price_order: bool
) -> None:
    # El precio arranca en 62 000: compras en 61 650, 61 750 y 61 850, y 61 950 vacío. La 2.ª
    # vela baja a 61 700 y cruza las de 61 850 y 61 750. Con el motor a solas (sin
    # `venue.fill_earlier`) llegan al revés: la respuesta a la de 61 750 (una venta en 61 850)
    # encuentra aún viva la compra de ese nivel, espera a su fill y se pone tras la respuesta
    # de esta (la venta de 61 950). Antes se perdía, y la 3.ª vela, que sube a 61 900, no
    # llenaba ninguna venta. Con `fill_earlier` llegan en el orden de los precios, y el grid
    # acaba igual. Si un Nautilus nuevo los entrega en orden él solo, el caso sin
    # `fill_earlier` falla: quizá sobre (docs/nautilus-2.md).
    if not in_price_order:
        monkeypatch.setattr(venue.HyperliquidModule, "fill_earlier", lambda module, cid: None)
    rows = [(62_000.0,) * 4, (62_000.0, 62_000.0, 61_700.0, 61_800.0),
            (61_800.0, 61_900.0, 61_800.0, 61_880.0), (61_880.0,) * 4]  # fmt: skip
    r = overflow_grid_run(tmp_path, rows)
    second = pd.Timestamp("2026-01-01 02:00", tz="UTC")
    bought = r.fills[(r.fills.ts_event == second)]
    assert list(bought.price) == ([61_850.0, 61_750.0] if in_price_order else [61_750.0, 61_850.0])
    orders = r.tables["orders"]
    sells = orders[(orders.side == "SELL") & (orders.submitted == second)]
    assert sorted(sells.price) == [61_850.0, 61_950.0]
    sold = r.fills[(r.fills.ts_event == second + pd.Timedelta("1h"))]
    assert list(sold.price) == [61_850.0]
    assert r.extra_metrics["grid_fills"] == 3


class FakeOrder(NamedTuple):
    """Lo que GridNeutral mira de una orden en la caché: si está cerrada, y si en el libro."""

    client_order_id: ClientOrderId
    is_closed: bool = False
    is_open: bool = True


class Offline(GridNeutral):
    """Un GridNeutral sin motor: la caché, el envío y la parada, de mentira y apuntados."""

    def __init__(self) -> None:
        iid = InstrumentId.from_str("BTCUSDT-PERP.BINANCE")
        super().__init__(
            GridNeutralConfig(
                instrument_id=iid, bar_type=BarType.from_str(f"{iid}-1-MINUTE-LAST-EXTERNAL"),
                lower=50_000.0, upper=60_000.0, levels=5, budget=1000.0, leverage=3.0,
            )
        )  # fmt: skip
        self.closed: set[ClientOrderId] = set()
        self.inflight: set[ClientOrderId] = set()  # enviadas y aún sin aceptar
        self.sent: list[tuple[int, OrderSide]] = []
        self.next_id = 0

    @property
    def cache(self) -> SimpleNamespace:
        def order(oid: ClientOrderId) -> FakeOrder:
            closed = oid in self.closed
            return FakeOrder(oid, closed, not closed and oid not in self.inflight)

        return SimpleNamespace(order=order)

    def submit(self, level: int, side: OrderSide) -> None:
        """Lo de `GridNeutral.submit` sin el motor: apunta lo que enviaría."""
        if self.stopped_at is not None:
            return
        self.pending.pop(level, None)
        if level in self.orders:
            return
        self.next_id += 1
        oid = ClientOrderId(f"O-{self.next_id}")
        self.orders[level], self.level_of[oid], self.side_of[oid] = oid, level, side
        self.sent.append((level, side))

    def cancel_all_orders(self, instrument_id: InstrumentId) -> None:
        """Sin motor no hay nada que cancelar."""

    def close_all_positions(self, instrument_id: InstrumentId) -> None:
        """Sin motor no hay nada que cerrar."""

    def fill(self, level: int) -> None:
        """Llena entera la orden del nivel `level` y se lo dice a la rejilla."""
        oid = self.orders[level]
        self.closed.add(oid)
        side = self.side_of[oid]
        self.on_order_filled(
            SimpleNamespace(
                client_order_id=oid, order_side=side, last_qty=Quantity.from_str("0.01000")
            )
        )


def two_buys() -> Offline:
    """Una rejilla con compras en los niveles 1 y 2, y el 3 vacío."""
    grid = Offline()
    grid.submit(1, OrderSide.BUY)
    grid.submit(2, OrderSide.BUY)
    grid.sent.clear()
    return grid


def test_offline_an_answer_waits_and_goes_after_the_late_fill() -> None:
    grid = two_buys()
    grid.fill(1)  # llega primero la de abajo: su respuesta (vender en 2) espera
    assert grid.sent == [] and grid.deferred == {2: OrderSide.SELL}
    grid.fill(2)
    assert grid.sent == [(3, OrderSide.SELL), (2, OrderSide.SELL)] and grid.deferred == {}


def test_an_order_still_in_flight_does_not_hold_the_answer() -> None:
    # La compra de 2 se envió en esta misma barra y aún no está en el libro: el precio no pudo
    # cruzarla antes. La respuesta de la de 1 no espera; se descarta, como siempre que su nivel
    # está ocupado (y como el oráculo).
    grid = two_buys()
    grid.inflight.add(grid.orders[2])
    grid.fill(1)
    assert grid.sent == [] and grid.deferred == {}


def test_a_stop_drops_the_answer_that_was_waiting() -> None:
    grid = two_buys()
    grid.fill(1)
    grid.stop_grid(1)
    assert grid.deferred == {}
    grid.fill(2)  # parado: el fill tardío ni se responde ni suelta la respuesta en espera
    assert grid.sent == []


def test_if_the_order_ahead_is_canceled_the_answer_takes_its_level() -> None:
    # La compra de 2 se cancela en vez de llenarse (en el simulador, por margen): el nivel queda
    # libre y la respuesta de la de 1 se pone ahí, en vez de reintentar la compra.
    grid = two_buys()
    grid.fill(1)
    grid.on_order_canceled(SimpleNamespace(client_order_id=grid.orders[2]))
    assert grid.sent == [(2, OrderSide.SELL)] and grid.pending == {} and grid.deferred == {}


# --- El oráculo sobre un barrido (estudio Lim-b): 45 combinaciones --------------------------------

HL = "BTC-USD-PERP.HYPERLIQUID"
INTERVAL_NAMES = {"1m": "1-MINUTE", "15m": "15-MINUTE", "1h": "1-HOUR", "4h": "4-HOUR"}
MONTHS = {
    "2020-03": ("2020-03-01", "2020-04-01"),  # el crash del 12 de marzo
    "2021-05": ("2021-05-01", "2021-06-01"),  # el del 19 de mayo
    "2022-11": ("2022-11-01", "2022-12-01"),  # FTX
    "2024-08": ("2024-08-01", "2024-09-01"),  # el del 5 de agosto
    "2024-09": ("2024-09-01", "2024-10-01"),
    "2025-10": ("2025-10-01", "2025-11-01"),  # el del 10 de octubre
    "2026-10": ("2026-10-01", "2026-11-01"),
}


class Combo(NamedTuple):
    """Una combinación del barrido: GridNeutral con 10 000 USDC, rango de los 30 días previos."""

    key: str
    start: str
    end: str
    levels: int
    bar: str = "1m"  # la de la estrategia y la de ejecución
    instrument: str = "BTCUSDT-PERP.BINANCE"
    leverage: float = 3.0
    margin_mode: str = "isolated"
    stop_k: float = 1.0


def sweep() -> list[Combo]:
    """Las 45 combinaciones del estudio Lim-b que el oráculo puede comparar.

    Las de estrategia y ejecución en el mismo marco, sin liquidación, sin órdenes denegadas o
    canceladas por margen y sin otra parada que la de su rango: lo que el oráculo no modela.
    """
    out = [
        Combo(f"A|{m}|L{n}", *MONTHS[m], n) for m in MONTHS for n in (20, 50, 100)
    ]  # BTCUSDT en 1m, isolated 3x, stop a un paso
    out += [
        Combo(f"B|{m}|L{n}|1x|no-stop", *MONTHS[m], n, leverage=1.0, stop_k=100.0)
        for m in ("2020-03", "2021-05", "2024-08", "2025-10")
        for n in (50, 100)
    ]  # a 1x y sin stop: la rejilla sigue viva en la caída
    out += [
        Combo(f"D|{m}|L50|{lev:g}x-{mode}", *MONTHS[m], 50, leverage=lev, margin_mode=mode)
        for m, lev, mode in (
            ("2024-08", 1.0, "isolated"),
            ("2024-08", 3.0, "cross"),
            ("2025-10", 1.0, "isolated"),
            ("2025-10", 10.0, "isolated"),
            ("2025-10", 20.0, "isolated"),
            ("2025-10", 3.0, "cross"),
        )  # fmt: skip
    ]
    out += [
        Combo(f"C|{m}|L{n}|{bar}", *MONTHS[m], n, bar=bar)
        for m in ("2024-08", "2025-10")
        for n in (20, 100)
        for bar in ("15m", "4h")
    ]  # marcos gruesos: un tick cruza muchos más niveles
    out += [
        Combo(f"E|HL-1h|L{n}", "2026-06-01", "2026-11-22", n, bar="1h", instrument=HL)
        for n in (20, 100)
    ]
    return out


# Las que corre check.sh (~20 s): 1m y marco grueso, denso y ancho, isolated y cross, BTCUSDT y
# Hyperliquid. La de 2024-09 con 100 niveles tiene toques exactos que el ruido de coma flotante
# hacía ver como cruces. La de cross, la más barata de las dos (la del 10 de octubre).
# Las 45, a mano: `uv run pytest -m '' -k across_the_sweep tests/test_grid.py` (unos 4 minutos;
# `-m oracle` corre solo las 39 marcadas).
CHECKED = {
    "A|2024-09|L100", "C|2024-08|L100|4h", "C|2025-10|L20|15m", "D|2025-10|L50|3x-cross",
    "E|HL-1h|L20", "E|HL-1h|L100",
}  # fmt: skip


def bars_of(instrument: str, bar: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Lee del catálogo las barras que cierran en [start, end), redondeadas a su precisión.

    `as_double()` deja ruido de coma flotante (59 844,99999999999 por 59 845,0): en un toque
    exacto de un nivel, el oráculo vería un cruce que Nautilus, que compara enteros, no ve.
    """
    btype = f"{instrument}-{INTERVAL_NAMES[bar]}-LAST-EXTERNAL"
    raw = ParquetDataCatalog(str(CATALOG)).bars(bar_types=[btype], start=start, end=end)
    bars = pd.DataFrame(
        {
            "ts": pd.to_datetime([b.ts_init for b in raw], utc=True),
            **{
                c: [round(getattr(b, c).as_double(), getattr(b, c).precision) for b in raw]
                for c in ("open", "high", "low", "close")
            },
        }
    )
    return bars[(bars.ts >= start) & (bars.ts < end)].reset_index(drop=True)


def combo_config(c: Combo) -> config.RunConfig:
    """La config de una combinación. En Hyperliquid, el rango sale de sus velas de 1h previas."""
    params: dict = {"levels": c.levels, "range_days": 30, "stop_k": c.stop_k}
    if c.instrument == HL:
        begin = pd.Timestamp(c.start, tz="UTC")
        before = bars_of(HL, "1h", begin - pd.Timedelta(days=30), begin)
        params |= {"lower": float(before.low.min()), "upper": float(before.high.max())}
    return config.from_dict(
        {
            "name": "grid-oracle-sweep",
            "family": "grid-oracle-sweep",
            "data": {"instrument": c.instrument, "bar": c.bar, "execution_bar": c.bar,
                     "start": c.start, "end": c.end, "catalog": str(CATALOG)},
            "account": {"capital": 10_000.0, "leverage": c.leverage, "margin_mode": c.margin_mode},
            "strategy": {"path": "cayiforge.strategies.grid_neutral:GridNeutral",
                         "params": params},
        }
    )  # fmt: skip


def merged(fills: list) -> list:
    """Junta los trozos de un mismo fill (instante, lado, precio y tipo), redondeados, en orden.

    Un cierre a mercado puede llenarse en varios fills, según el volumen de la vela.
    """
    out: dict[tuple, float] = {}
    for ts, side, px, qty, kind in fills:
        key = (ts, side, round(px, 2), kind)
        out[key] = round(out.get(key, 0.0) + qty, 5)
    return sorted((ts, side, px, q, kind) for (ts, side, px, kind), q in out.items())


def has_bars(instrument: str, bar: str) -> bool:
    """Dice si el catálogo local tiene esas barras."""
    return (CATALOG / "data" / "bar" / f"{instrument}-{INTERVAL_NAMES[bar]}-LAST-EXTERNAL").exists()


@pytest.mark.parametrize(
    "c",
    [pytest.param(c, marks=[] if c.key in CHECKED else [pytest.mark.oracle]) for c in sweep()],
    ids=lambda c: c.key,
)
def test_the_grid_fills_are_the_oracles_across_the_sweep(c: Combo) -> None:
    # Con el modelo de llenado (todas las atravesadas) y la rejilla robusta al orden, Nautilus da
    # exactamente los fills del oráculo en las 45 combinaciones del estudio Lim-b (hoy, sin los
    # dos, en 9 de 45).
    if not has_bars(c.instrument, c.bar):
        pytest.skip(f"sin {c.instrument} {c.bar} en el catálogo local")
    r = runner.run(combo_config(c))
    m = r.extra_metrics
    # Lo que el oráculo no modela no tiene que haber pasado.
    assert r.liquidation is None and m["limits_skipped"] == 0
    assert m["orders_margin_rejected"] == 0 and m["orders_margin_canceled"] == 0
    assert m["grid_stop_reason"] in (None, grid_neutral.OUT_OF_RANGE)
    begin, finish = pd.Timestamp(c.start, tz="UTC"), pd.Timestamp(c.end, tz="UTC")
    expected = oracle(
        bars_of(c.instrument, c.bar, begin, finish), list(r.tables["levels"].price),
        m["grid_qty"], m["grid_lower"], m["grid_upper"], stop_k=c.stop_k,
    )  # fmt: skip
    got = [
        (f.ts_event, f.order_side, f.price, f.quantity, f.order_type) for f in r.fills.itertuples()
    ]
    assert merged(got) == merged(expected)
    fingerprint.check(f"oracle|{c.key}", r)  # y todas sus tablas, celda a celda
