"""El simulador de backtest sobre precios sintéticos, donde cada cifra se puede calcular a mano."""

import dataclasses
import importlib
import inspect
import itertools
import json
import os
import pkgutil
import shutil
import subprocess
import time
import uuid
import warnings
from collections.abc import Mapping, Sequence
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from nautilus_trader.config import StrategyConfig
from nautilus_trader.core import nautilus_pyo3 as nt
from nautilus_trader.core.data import Data
from nautilus_trader.core.message import Event
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import Bar, BarType, FundingRateUpdate
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders import Order
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from nautilus_trader.trading.strategy import Strategy

import cayiforge.strategies
from cayiforge.backtest import (
    config,
    grid_pnl,
    hl_rules,
    hold_ref,
    margin,
    metric_help,
    metrics,
    report,
    runner,
    selection,
    stops,
    store,
    sweep,
    trials,
    venue,
)
from cayiforge.data import binance
from cayiforge.data.bars import INTERVALS, candles_to_bars, resample
from cayiforge.panel.api import create_app
from cayiforge.strategies.grid_neutral import GridNeutral, GridNeutralConfig

INST = binance.instrument("BTCUSDT")
T0 = pd.Timestamp("2026-01-01", tz="UTC")
HL = InstrumentId.from_str("BTC-USD-PERP.HYPERLIQUID")
FEE = 0.00045


def as_first_imported(path: str) -> None:
    """Deja la estrategia `path` como en un proceso nuevo, que toma su hash al importarla.

    Otro test pudo importarla sin tomarlo, y sus runs no se podrían congelar. Para el resto de la
    sesión, y no con `monkeypatch.setitem`: al acabar, él quitaría el hash con el módulo ya
    importado, y los tests siguientes que congelan un run suyo fallarían según el orden. El del
    disco es el del código cargado: ningún test edita una estrategia del repo.
    """
    trials.LOADED_STRATEGIES.setdefault(path.split(":")[0], trials.strategy_sha256(path))


def make_catalog(
    path: Path,
    closes: list[float],
    funding_rate: float | None = 0.0,
    funding_from: int = 0,
    ohlc: Sequence[tuple[float, float, float, float]] | None = None,
    volume: float = 1000.0,
    start: pd.Timestamp = T0,
) -> str:
    """Crea un catálogo de prueba con barras horarias y funding de Hyperliquid.

    Cada barra abre en el cierre anterior y va en línea recta a su cierre; el funding (nulo
    salvo que se pida otro, y ninguno con None) se paga justo después de cada cierre a partir de
    la barra `funding_from`. Con `ohlc`, las barras son esas tuplas (o, h, l, c) tal cual. Con
    poco `volume`, Nautilus parte una orden a mercado grande en varios fills. Con otro `start`,
    las barras empiezan ahí: así se añade a un catálogo que ya existe otro tramo, que no se pise
    con los que tiene.
    """
    opens = [closes[0]] + closes[:-1]
    idx = pd.date_range(start, periods=len(closes), freq="1h")
    candles = pd.DataFrame(
        {"open": opens, "high": np.maximum(opens, closes), "low": np.minimum(opens, closes),
         "close": closes, "volume": volume},
        index=idx,
    )  # fmt: skip
    if ohlc is not None:
        candles[["open", "high", "low", "close"]] = np.array(ohlc, dtype=float)
    catalog = ParquetDataCatalog(str(path))
    catalog.write_data([INST])
    catalog.write_data(candles_to_bars(candles, INST, INTERVALS["1h"]))
    if funding_rate is not None:
        catalog.write_data(
            [
                FundingRateUpdate(
                    instrument_id=HL,
                    rate=Decimal(str(funding_rate)),
                    interval=60,
                    ts_event=ts,
                    ts_init=ts,
                )
                for ts in (idx[funding_from:] + pd.Timedelta("1h48ms")).as_unit("ns").asi8
            ]
        )
    return str(path)


def run_config(
    catalog: str,
    leverage: float,
    exposure: float,
    slippage_bps: float = 0.0,
    execution_bar: str = "1h",
) -> config.RunConfig:
    """Construye la config de prueba: sin slippage ni barras de 1m salvo que se pidan.

    Así las demás cifras se pueden calcular a mano sobre las barras horarias.
    """
    return config.from_dict(
        {
            "name": "test",
            "family": "test",
            "data": {
                "instrument": str(INST.id),
                "bar": "1h",
                "catalog": catalog,
                "execution_bar": execution_bar,
            },
            # Cross: las cifras a mano de estos tests suponen que toda la cuenta respalda.
            "account": {"capital": 10_000.0, "leverage": leverage, "margin_mode": "cross"},
            "venue": {"slippage_bps": slippage_bps},
            "strategy": {
                "path": "cayiforge.strategies.hold:Hold",
                "params": {"exposure": exposure},
            },
        }
    )


def exact(exposure: float) -> float:
    """Devuelve el `exposure` con que la Hold compra justo `exposure` veces la equity al cierre.

    La Hold calcula su tamaño al cierre con el colchón de envío (compra un 0,5 % menos, M19-3);
    para las cifras a mano de estos tests hace falta la cantidad redonda. Un pelo de más para que
    el redondeo al lote no la deje un lote por debajo. Necesita un apalancamiento con esa holgura
    (10 BTC con 10 000 ya no caben a 10x).
    """
    return exposure * (1 + margin.MARKET_BUFFER_BPS / 10_000) * (1 + 1e-7)


def test_fees_and_funding_on_a_flat_price(tmp_path: Path) -> None:
    n, rate = 24, 0.0001
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * n, rate), leverage=5, exposure=exact(2))
    r = runner.run(cfg)
    m = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 5, r.liquidation)

    # 2 BTC comprados al primer cierre; el funding vence justo después de cada cierre, y la barra
    # siguiente al último cierre nunca llega, así que la posición paga n - 1 veces.
    fee, funding = 2 * 10_000 * FEE, -(n - 1) * 2 * 10_000 * rate
    assert len(r.funding) == n - 1
    assert m["commissions"] == pytest.approx(fee)
    assert m["funding"] == pytest.approx(funding)
    assert m["equity_end"] == pytest.approx(10_000 - fee + funding)
    assert m["trading_pnl"] == pytest.approx(0, abs=1e-6)
    assert m["time_in_market"] == 1.0  # en largo de la primera muestra a la última
    assert m["exposure_max"] == pytest.approx(20_000 / m["equity_end"])
    assert not m["liquidated"]
    (trade,) = r.trades.itertuples()
    assert not trade.closed and trade.funding == pytest.approx(funding)
    assert trade.equity_at_open == 10_000  # antes de la comisión de entrada
    # La API lo dice, para el aviso de que la tabla no suma el Net PnL.
    run_dir = store.save(tmp_path / "runs", r, m | r.extra_metrics)
    client = TestClient(create_app(tmp_path), base_url="http://127.0.0.1:5173")
    assert client.get(f"/api/runs/{run_dir.name}").json()["open_positions"] == 1


# Largo de 10 BTC a 10 000 con 9 955 de balance (10 000 menos la comisión), en cross y a 11x: a
# 10x no cabría, porque la orden a mercado se comprueba al cierre más el colchón. La equity toca el
# margen de mantenimiento del 1,25 % en (100 000 - 9 955) / (10 x 0,9875) = 9 118,48, y sus 2/3
# (el backstop) en (100 000 - 9 955) / (10 x (1 - 0,0125 x 2/3)) = 9 080,17.
BALANCE = 10_000 - 10 * 10_000 * FEE
LIQ_PX = (100_000 - BALANCE) / (10 * (1 - 0.0125))
BACKSTOP_PX = (100_000 - BALANCE) / (10 * (1 - 0.0125 * 2 / 3))


def test_a_fixed_hourly_rate_without_proxy_instrument(tmp_path: Path) -> None:
    # Sin instrumento proxy, antes del funding de Hyperliquid se paga una tasa fija cada hora
    # (como en las configs antiguas): aquí, de la 1 h (justo tras la compra) a las 15 h, y desde
    # las 16 h, Hyperliquid.
    path = make_catalog(tmp_path, [10_000.0] * 24, 0.0001, funding_from=15)
    cfg = run_config(path, leverage=1, exposure=1)
    fixed = dataclasses.replace(
        cfg.venue, funding_proxy_instrument="", funding_proxy_factor=0.0,
        funding_proxy_intercept=0.00002,
    )  # fmt: skip
    f = runner.run(dataclasses.replace(cfg, venue=fixed)).funding
    assert list(f[f.proxy].rate) == [0.00002] * 15
    assert f[f.proxy].ts.iloc[0] == T0 + pd.Timedelta("1h1ms")
    assert len(f[~f.proxy]) == 8


def test_a_missing_funding_proxy_fails(tmp_path: Path) -> None:
    # El funding de Hyperliquid empieza en la hora 16 y no hay funding de Binance que lo supla.
    path = make_catalog(tmp_path, [10_000.0] * 24, 0.0001, funding_from=15)
    with pytest.raises(runner.MissingData, match="does not cover"):
        runner.run(run_config(path, leverage=1, exposure=1))
    with pytest.raises(runner.MissingData, match="does not cover"):
        runner.run(run_config(make_catalog(tmp_path / "none", [1.0] * 3, None), 1, 1))


def test_only_missing_data_is_missing_data(tmp_path: Path) -> None:
    # `runner.MissingData` es lo que lanza `prepare` cuando al run le faltan datos del catálogo
    # (aquí, las barras; el funding y las de ejecución, en sus tests). Es un `ValueError`, como
    # antes, pero quien deba distinguirlo (la banda de una congelada) no tiene que leer el texto.
    path = make_catalog(tmp_path, [10_000.0] * 3)
    cfg = run_config(path, 1, 1)
    later = dataclasses.replace(cfg.data, start="2027-01-01", end="2027-02-01")
    with pytest.raises(runner.MissingData, match="no .* bars between") as missing:
        runner.prepare(dataclasses.replace(cfg, data=later))
    assert isinstance(missing.value, ValueError)
    # Lo demás que `prepare` rechaza no es falta de datos: una config mal puesta o unos
    # parámetros que la estrategia no acepta.
    share = dataclasses.replace(cfg.data, max_unwatched_share=float("nan"))
    one_level = grid_config(path, levels=1)
    for bad in (dataclasses.replace(cfg, data=share), one_level):
        with pytest.raises(ValueError) as other:
            runner.prepare(bad)
        assert type(other.value) is ValueError


def test_execution_bars_come_before_the_strategys(tmp_path: Path) -> None:
    # La barra de 1m que cierra con la primera horaria (01:00) está a 10 100, y la horaria a
    # 10 000. La orden a mercado de Hold se llena a 10 100 solo si el minuto llegó antes. A 2x: la
    # Hold calcula su tamaño con su cierre (10 000) y el margen se comprueba con el del minuto.
    path = make_catalog(tmp_path, [10_000.0, 10_000.0, 10_000.0])
    minutes = pd.date_range(T0, periods=180, freq="1min")  # aperturas; cierres 00:01 ... 03:00
    closes = pd.Series(10_000.0, index=minutes)
    closes.at[T0 + pd.Timedelta("59min")] = 10_100.0
    candles = pd.DataFrame(
        {"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1000.0}
    )
    ParquetDataCatalog(path).write_data(candles_to_bars(candles, INST, INTERVALS["1m"]))
    r = runner.run(run_config(path, 2, 1, execution_bar="1m"))
    assert r.fills.ts_event.iloc[0] == T0 + pd.Timedelta("1h")
    assert r.fills.price.iloc[0] == 10_100.0
    assert list(r.equity.ts) == [T0 + pd.Timedelta(f"{h}h") for h in (1, 2, 3)]  # solo las horarias


def test_missing_execution_minutes_are_counted_and_capped(tmp_path: Path) -> None:
    path = make_catalog(tmp_path, [10_000.0] * 3)
    minutes = pd.date_range(T0, periods=180, freq="1min")
    minutes = minutes.delete(range(70, 76))  # faltan 6 minutos dentro de la 2.ª hora
    closes = pd.Series(10_000.0, index=minutes)
    candles = pd.DataFrame(
        {"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1000.0}
    )
    ParquetDataCatalog(path).write_data(candles_to_bars(candles, INST, INTERVALS["1m"]))
    cfg = run_config(path, 1, 1, execution_bar="1m")
    with pytest.raises(runner.MissingData, match="max_unwatched_share"):
        runner.run(cfg)  # 6 de 120 minutos es un 5 %, por encima del 1 % por defecto
    lenient = dataclasses.replace(cfg.data, max_unwatched_share=0.1)
    r = runner.run(dataclasses.replace(cfg, data=lenient))
    assert r.extra_metrics["unwatched_minutes"] == 6


Ohlc = tuple[float, float, float, float]


def flat(price: float) -> Ohlc:
    """Una vela plana en `price`."""
    return (price, price, price, price)


def series_catalog(
    path: Path,
    series: dict[str, dict[int, Ohlc]],
    funding_hours: int,
    funding_rate: float = 0.0,
    volumes: Mapping[str, float] | None = None,
) -> str:
    """Crea un catálogo con las velas de cada intervalo de `series`, para la incubación.

    :param series: por intervalo ("15m"), la vela (o, h, l, c) de cada una que hay, por los
        minutos que van de T0 a su apertura; las que no están, faltan.
    :param funding_hours: cuántos pagos del funding de Hyperliquid, uno por hora desde T0, 48 ms
        después de la hora en punto, a `funding_rate`.
    :param volumes: el volumen de cada vela de un intervalo; 1000 en los que no diga.
    """
    catalog = ParquetDataCatalog(str(path))
    catalog.write_data([INST])
    for interval, rows in series.items():
        opens = T0 + pd.to_timedelta(list(rows), unit="min")
        candles = pd.DataFrame(list(rows.values()), index=opens, columns=OHLC)
        candles = candles.astype(float).assign(volume=(volumes or {}).get(interval, 1000.0))
        catalog.write_data(candles_to_bars(candles, INST, INTERVALS[interval]))
    hours = pd.date_range(T0, periods=funding_hours, freq="1h") + pd.Timedelta("48ms")
    catalog.write_data(
        [
            FundingRateUpdate(
                instrument_id=HL, rate=Decimal(str(funding_rate)), interval=60, ts_event=ts,
                ts_init=ts,
            )
            for ts in hours.as_unit("ns").asi8
        ]
    )  # fmt: skip
    return str(path)


OHLC = ["open", "high", "low", "close"]


def quarters_catalog(
    path: Path, quarters: Sequence[Ohlc], minutes: dict[int, Ohlc], funding_rate: float = 0.0
) -> str:
    """Crea un catálogo con barras de 15m desde T0 y las de 1m de `minutes`, para la incubación.

    :param quarters: la vela (o, h, l, c) de cada barra de 15m, en orden.
    :param minutes: la de cada minuto que hay, por los minutos que van de T0 a su apertura; los
        que no están, faltan.
    :param funding_rate: el de Hyperliquid, que se paga 48 ms después de cada hora en punto.
    """
    series = {"15m": {15 * k: q for k, q in enumerate(quarters)}, "1m": minutes}
    return series_catalog(path, series, len(quarters) // 4 + 1, funding_rate)


def quarters_config(
    path: str, plan: tuple[str, ...], leverage: float = 2, bar: str = "15m"
) -> config.RunConfig:
    """Construye la config de Orders con `plan` sobre barras de 15m (u otras), ejecutada en 1m."""
    cfg = run_config(path, leverage, 1, execution_bar="1m")
    return dataclasses.replace(
        cfg,
        data=dataclasses.replace(cfg.data, bar=bar),
        strategy=config.Strategy(f"{__name__}:Orders", {"orders": plan}),
    )


def incubation_run(cfg: config.RunConfig) -> runner.Result:
    """Simula `cfg` en el modo de incubación, sin apuntarlo en el registro."""
    return runner.simulate(runner.prepare(cfg, incubation=True), "incubation", T0)


def at(minutes: int) -> pd.Timestamp:
    """El instante a `minutes` de T0."""
    return T0 + pd.Timedelta(minutes=minutes)


def gap_metrics(r: runner.Result) -> tuple[float, int, int, int]:
    """Los minutos sin 1m de un run de incubación: (sin 1m, con vela gruesa, planas, sin nada)."""
    m = r.extra_metrics
    assert m["incubation"] is True
    return (
        m["unwatched_minutes"],
        m["gap_minutes_coarse"],
        m["gap_closes_flat"],
        m["gap_minutes_unexecuted"],
    )


@pytest.mark.parametrize(
    ("gap", "refusal", "executed"),
    [
        # 20 minutos entre dos barras de 15m: a cada una le quedan 5, pero son 20 de 165. Ninguna
        # vela cabe entera: una plana en el cierre de la 01:00, y lo demás, sin ejecutar.
        (range(50, 70), "max_unwatched_share", (0, 1, 20)),
        # La barra de 01:00 a 01:15, entera: se ejecuta con ella.
        (range(60, 75), "1 .*15-MINUTE.* bars without", (15, 0, 0)),
    ],
)
def test_incubation_mode_simulates_through_missing_execution_bars(
    tmp_path: Path, gap: range, refusal: str, executed: tuple[int, int, int]
) -> None:
    minutes = {m: flat(10_000.0) for m in range(180) if m not in gap}
    path = quarters_catalog(tmp_path, [flat(10_000.0)] * 12, minutes)
    cfg = quarters_config(path, ("BUY 1.00000",))
    with pytest.raises(runner.MissingData, match=refusal):
        runner.run(cfg)  # el backtest de siempre se sigue negando
    r = incubation_run(cfg)
    assert gap_metrics(r) == (len(gap), *executed)
    # Hasta el final de lo pedido: las 12 barras, con la posición de la primera.
    assert list(r.equity.ts) == [at(15 * k) for k in range(1, 13)]
    assert list(r.equity.position) == [1.0] * 12


def test_incubation_mode_without_any_execution_bar_runs_on_the_strategy_candles(
    tmp_path: Path,
) -> None:
    # Sin ningún 1m no hay "nada que simular": una plana en el primer cierre y, desde ahí, cada
    # vela de la estrategia como barra de ejecución. Que eso no tenga veredicto lo dice la regla
    # de huecos (todo son huecos), no un error del programa.
    quarters = [flat(10_000.0), (10_000.0, 10_000.0, 9_800.0, 9_950.0)] + [flat(9_950.0)] * 10
    path = quarters_catalog(tmp_path, quarters, {})
    cfg = quarters_config(path, ("BUY 1.00000;BUY 0.50000 @ 9900",))
    with pytest.raises(runner.MissingData, match="11 .*15-MINUTE.* bars without"):
        runner.run(cfg)
    r = incubation_run(cfg)
    opened, limit = r.fills.itertuples()
    assert (opened.ts_event, opened.price) == (at(15), 10_000.0)
    assert (limit.ts_event, limit.price) == (at(30), 9_900.0)
    assert list(r.equity.ts) == [at(15 * k) for k in range(1, 13)]
    assert gap_metrics(r) == (165, 165, 1, 0)
    (warned,) = r.warnings
    assert warned == {
        "code": "gap_execution",
        "text": "165 minutes without a 1m bar: 165 executed on coarser candles (15m: 165) and 0 "
        "not executed; 1 strategy closes executed on a flat bar at their close",
    }
    assert "gap_execution" in metric_help.WARNINGS


@pytest.mark.parametrize("share", [None, "0.5", True, float("nan"), float("inf")])
def test_an_unwatched_share_that_is_not_a_finite_number_is_refused(
    tmp_path: Path, share: object
) -> None:
    # Revisor del paso 2 de la incubación, M-2: con `null` (un config.json lo admite) el run
    # entraba en el modo de incubación sin pedirlo. Y `true`, `nan` o `inf` (un TOML los admite)
    # corrían sin tope. La barra de 01:00 a 01:15 no tiene ningún 1m: nada de esto la simula.
    minutes = {m: flat(10_000.0) for m in range(180) if m not in range(60, 75)}
    path = quarters_catalog(tmp_path, [flat(10_000.0)] * 12, minutes)
    cfg = quarters_config(path, ("BUY 1.00000",))
    saved = tmp_path / "config.json"
    described = dataclasses.asdict(cfg)
    described["data"]["max_unwatched_share"] = share
    saved.write_text(json.dumps(described))  # null, "0.5", true, NaN, Infinity
    loaded = config.load(saved)
    for prepare in (runner.run, runner.prepare, lambda c: runner.prepare(c, incubation=True)):
        with pytest.raises(ValueError, match="max_unwatched_share must be a finite number"):
            prepare(loaded)
    with pytest.raises(runner.MissingData, match="bars without"):
        runner.run(cfg)  # con su número, el backtest de siempre se niega por lo de siempre


def gap_scenario(tmp_path: Path, hidden: Ohlc, after: float = 9_950.0) -> str:
    """Crea el catálogo del hueco de 00:55 a 01:20: la barra de 01:00 a 01:15, sin ningún 1m.

    Antes, todo plano a 10 000. `hidden` es la vela de 15m de ese cuarto de hora, lo que pasó en
    el hueco; después, plano a `after`, salvo el minuto de 01:40, que baja a 9 890.
    """
    quarters = [flat(10_000.0)] * 4 + [hidden] + [flat(after)] * 7
    minutes = {m: flat(10_000.0 if m < 60 else after) for m in range(180) if not 55 <= m < 80}
    minutes[100] = (after, after, min(after, 9_890.0), after)
    return quarters_catalog(tmp_path, quarters, minutes, funding_rate=0.001)


def test_incubation_mode_executes_a_gap_on_the_candle_that_fits_whole(tmp_path: Path) -> None:
    # Cayi, Inc-4 = C (2026-12-04; docs/backtest.md, "Incubación"). Faltan los minutos de 00:55
    # a 01:20. En el hueco el precio baja a 9 800 y queda en 9 950: lo dice la vela de 15m de
    # 01:00 a 01:15, que cabe entera en el hueco y se ejecuta como una barra más.
    path = gap_scenario(tmp_path, (10_000.0, 10_000.0, 9_800.0, 9_950.0))
    plan = ("BUY 1.00000;BUY 0.50000 @ 9900", "", "", "", "SELL 0.50000")
    r = incubation_run(quarters_config(path, plan))
    assert r.liquidation is None
    opened, limit, sold = r.fills.itertuples()
    # La límite de 9 900, atravesada en el hueco, se llena dentro de esa vela (antes esperaba
    # hasta la 01:41, cuando la atravesaba una de 1m).
    assert (limit.order_type, limit.price, limit.ts_event) == ("LIMIT", 9_900.0, at(75))
    # La orden a mercado de la 01:15, al cierre real (9 950) y no al de antes del hueco, y la
    # cuenta se valora ahí.
    assert (sold.order_type, sold.price, sold.ts_event) == ("MARKET", 9_950.0, at(75))
    curve = r.equity.set_index("ts")
    assert curve.price[at(75)] == 9_950.0
    # La barra de la 01:00 solo tiene sin 1m sus últimos 5 minutos: ninguna vela cabe, y su
    # cierre se ejecuta con una plana (10 000). De 00:55 a 00:59 y de 01:15 a 01:19, nada.
    assert curve.price[at(60)] == 10_000.0
    assert gap_metrics(r) == (25, 15, 1, 10)
    # El funding de la 01:00 se cobra al llegar la vela del hueco, con la posición de su
    # apertura (1 BTC; antes, con los 0,5 de después de vender) y el último cierre anterior.
    first = r.funding.iloc[0]
    assert first.ts == T0 + pd.Timedelta("1h48ms")
    assert (first.position, first.price) == (1.0, 10_000.0)
    (warned,) = r.warnings
    assert warned["code"] == "gap_execution"
    assert warned["text"] == (
        "25 minutes without a 1m bar: 15 executed on coarser candles (15m: 15) and 10 not "
        "executed; 1 strategy closes executed on a flat bar at their close"
    )


@pytest.mark.parametrize("after", [9_950.0, 9_000.0])
def test_incubation_mode_sees_the_liquidation_inside_a_gap(tmp_path: Path, after: float) -> None:
    # A 20x, el hueco esconde una caída a 9 000. Antes no se veía si el precio se recuperaba
    # (9 950), y si no (9 000) liquidaba al volver el 1m, a la 01:21. Ahora, contra el rango de
    # la vela del hueco, como en cualquier barra: en el backstop, a la 01:15.
    path = gap_scenario(tmp_path, (10_000.0, 10_000.0, 9_000.0, after), after)
    r = incubation_run(quarters_config(path, ("BUY 15.00000",), leverage=20))
    liq = r.liquidation
    assert liq is not None and liq["ts"] == at(75).value
    assert liq["backstop"] and liq["price"] == pytest.approx(9_426.3866, abs=1e-4)
    assert r.equity.ts.iloc[-1] == at(75)


def path_minutes(points: Sequence[float]) -> dict[int, Ohlc]:
    """Los 15 minutos de 01:00 a 01:15, en tramos rectos iguales que pasan por `points`."""
    edges = np.interp(np.linspace(0, len(points) - 1, 16), range(len(points)), points)
    pairs = itertools.pairwise(round(float(edge), 2) for edge in edges)
    return {60 + k: (a, max(a, b), min(a, b), b) for k, (a, b) in enumerate(pairs)}


def whole_and_gap(
    tmp_path: Path,
    plan: tuple[str, ...],
    candle: Ohlc,
    points: Sequence[float],
    leverage: float,
    margin_mode: str = "isolated",
    first: float = 10_000.0,
) -> tuple[runner.Result, runner.Result]:
    """Simula `plan` con el 1m entero y con un hueco de 01:00 a 01:15 que solo ve `candle`.

    Hasta la 01:00 el precio está en 10 000; después, en el cierre de `candle`.

    :param candle: la vela de 15m de 01:00 a 01:15.
    :param points: el camino del precio dentro de ella, para las velas de 1m del run entero.
    :param first: el precio del primer cuarto de hora, si no es 10 000: lo que `plan` compre o
        venda a mercado en su primera barra se llena ahí.
    :returns: el run con el 1m entero (un backtest de siempre) y el de incubación con el hueco.
    """
    after = candle[3]
    quarters = [flat(first)] + [flat(10_000.0)] * 3 + [candle] + [flat(after)] * 7
    minutes = {m: flat(first if m < 15 else 10_000.0 if m < 60 else after) for m in range(180)}
    minutes |= path_minutes(points)

    def cfg(path: str) -> config.RunConfig:
        base = quarters_config(path, plan, leverage)
        account = dataclasses.replace(base.account, margin_mode=margin_mode)
        return dataclasses.replace(base, account=account)

    whole = runner.run(cfg(quarters_catalog(tmp_path / "whole", quarters, minutes)))
    gap = {m: ohlc for m, ohlc in minutes.items() if not 60 <= m < 75}
    holed = incubation_run(cfg(quarters_catalog(tmp_path / "gap", quarters, gap)))
    assert gap_metrics(holed) == (15, 15, 0, 0)
    return whole, holed


# Cómo acabó un run: la equity final y, si liquidó, (posición, precio, backstop, tras fills).
Ended = tuple[float, tuple[float, float, bool, bool] | None]


def ended(r: runner.Result) -> Ended:
    """Cómo acabó `r`, redondeado al céntimo (`Ended`)."""
    equity, liq = round(float(r.equity.equity.iloc[-1]), 2), r.liquidation
    if liq is None:
        return equity, None
    return equity, (liq["position"], round(liq["price"], 2), liq["backstop"], liq["after_fills"])


def limit_prices(r: runner.Result) -> list[float]:
    """Los precios de las límites que se llenaron en `r`, en el orden en que el módulo las vio."""
    return list(r.fills.price[r.fills.order_type == "LIMIT"])


@pytest.mark.parametrize(
    ("low", "whole", "gap"),
    [
        # Hasta 9 000 la límite se llena antes, mete su margen y aleja la liquidación (de 9 114
        # a 8 977): no liquida, y la cuenta carga con 2 BTC. Con la vela de 15m, lo mismo.
        (9_000.0, (8_294.05, None), (8_294.05, None)),
        # Hasta 8 900 liquida 2 BTC y dos márgenes. La vela de 15m llega además al precio del
        # backstop, y se supone que se quedó con la posición (D-1: lo pesimista, 216 peor).
        (
            8_900.0,
            (8_246.42, (2.0, 8_980.23, False, False)),
            (8_030.00, (2.0, 8_942.50, True, True)),
        ),
    ],
)
def test_limits_on_the_way_to_the_liquidation_fill_before_it(
    tmp_path: Path, low: float, whole: Ended, gap: Ended
) -> None:
    # Cayi, Inc-9 = a (M-1 del revisor de Inc-4). Isolated a 10x, 1 BTC a 10 000 y una compra
    # de 1 BTC esperando a 9 700; de 01:00 a 01:15 el precio baja sin saltos hasta `low`. Antes,
    # con la vela de 15m de un hueco, el módulo liquidaba la posición de la apertura contra el
    # mínimo sin llenar la límite que el precio cruzó por el camino: 1 BTC en el backstop
    # (9 080,17) y 9 000,00 de equity en los dos casos, 706 y 754 mejor que con el 1m.
    plan = ("BUY 1.00000;BUY 1.00000 @ 9700",)
    truth, r = whole_and_gap(tmp_path, plan, (10_000.0, 10_000.0, low, low), [10_000.0, low], 10)
    assert (ended(truth), ended(r)) == (whole, gap)
    assert limit_prices(truth) == limit_prices(r) == [9_700.0]
    assert r.fills.ts_event.iloc[1] == at(75)
    assert r.extra_metrics["limits_skipped"] == 0


@pytest.mark.parametrize("margin_mode", ["isolated", "cross"])
def test_one_minute_through_a_limit_and_the_liquidation_price_fills_the_limit_first(
    tmp_path: Path, margin_mode: str
) -> None:
    # No es del modo de incubación: en el backtest de siempre, una sola vela de 1m que cruza la
    # límite (9 700) y el precio de liquidación de la apertura (9 114 en isolated). Antes, en
    # isolated liquidaba 1 BTC (9 000,00); ahora llena la límite y aguanta, como en cross, donde
    # la apertura nunca liquidó (toda la cuenta la respalda).
    low = 9_000.0
    quarters = [flat(10_000.0)] * 4 + [(10_000.0, 10_000.0, low, low)] + [flat(low)] * 7
    minutes = {m: flat(10_000.0 if m < 60 else low) for m in range(180)}
    minutes[60] = (10_000.0, 10_000.0, low, low)
    path = quarters_catalog(tmp_path, quarters, minutes)
    cfg = quarters_config(path, ("BUY 1.00000;BUY 1.00000 @ 9700",), leverage=10)
    account = dataclasses.replace(cfg.account, margin_mode=margin_mode)
    r = runner.run(dataclasses.replace(cfg, account=account))
    assert r.liquidation is None
    assert r.equity.equity.iloc[-1] == pytest.approx(8_294.045, abs=0.001)
    assert limit_prices(r) == [9_700.0] and r.fills.ts_event.iloc[1] == at(61)


def test_what_lies_beyond_the_liquidation_on_the_way_is_not_filled(tmp_path: Path) -> None:
    # Además de la compra de 9 700, otra a 8 950, más allá del precio de liquidación de los
    # 2 BTC (8 977), y una venta a 10 050. La vela sube a 10 100 y baja a 8 900. Si bajó primero
    # (aquí lo peor, y lo que vale), liquidó 2 BTC antes de llegar a 8 950 y de volver a
    # 10 050: ninguna de las dos se llena, y no cuentan como límites saltadas. Si subió primero,
    # vendió 0,5 BTC, llenó las dos compras sin liquidar y acabó ganando.
    plan = ("BUY 1.00000;BUY 1.00000 @ 9700;BUY 1.00000 @ 8950;SELL 0.50000 @ 10050",)
    candle = (10_000.0, 10_100.0, 8_900.0, 10_100.0)
    down_first, r = whole_and_gap(
        tmp_path / "down", plan, candle, [10_000.0, 8_900.0, 10_100.0], 10
    )
    up_first, _ = whole_and_gap(
        tmp_path / "up", plan, candle, [10_000.0, 10_100.0, 8_900.0, 10_100.0], 10
    )
    assert ended(down_first) == (8_246.42, (2.0, 8_980.23, False, False))
    assert ended(up_first) == (11_616.95, None)
    assert ended(r) == (8_030.00, (2.0, 8_942.50, True, True))
    assert limit_prices(r) == [9_700.0] and list(r.fills.order_type)[-1] == "LIQUIDATION"
    assert r.extra_metrics["limits_skipped"] == 0
    orders = r.tables["orders"].set_index("price")
    assert orders.loc[[8_950.0, 10_050.0], "filled_qty"].tolist() == [0.0, 0.0]
    assert not orders.loc[[8_950.0, 10_050.0], "after_liquidation"].any()


@pytest.mark.parametrize(
    ("plan", "candle", "points", "leverage", "mae"),
    [
        # 1 BTC a 10x y una compra de 0,01 a 9 700; la vela baja a 5 000 y liquida 1,01 BTC en el
        # backstop, a 9 077,44. Antes: −5 000,00, la de 1 BTC hasta 5 000.
        (
            ("BUY 1.00000;BUY 0.01000 @ 9700",),
            (10_000.0, 10_000.0, 5_000.0, 5_000.0),
            [10_000.0, 5_000.0],
            10,
            -928.78,
        ),
        # A 3x y con tres compras: liquida tras llenar la primera (7 648). Es la semilla 1256 del
        # revisor de Inc-9 sin sus dos ventas: con ellas, la vela ya sube primero (abajo,
        # `test_inside_a_bar_the_worse_of_its_two_ways_counts`). Antes: −6 428,59.
        (
            ("BUY 1.04598;BUY 0.79888 @ 5682;BUY 0.26559 @ 7648;BUY 1.87160 @ 6266",),
            (10_000.0, 10_000.0, 3_854.0, 3_854.0),
            [10_000.0, 3_854.0],
            3,
            -4_088.65,
        ),
    ],
)
def test_the_mae_of_a_candle_that_liquidates_on_the_way_stops_at_each_fill(
    tmp_path: Path,
    plan: tuple[str, ...],
    candle: Ohlc,
    points: list[float],
    leverage: float,
    mae: float,
) -> None:
    # Revisor de Inc-9 e Inc-7, M-2. La posición de la apertura solo existió hasta el primer
    # fill del camino, y la que dejó, hasta la liquidación: la MAE no pasa de ahí
    # (docs/backtest.md, "Por operación"), igual que con el 1m.
    truth, r = whole_and_gap(tmp_path, plan, candle, points, leverage)
    assert ended(truth)[0] == ended(r)[0]
    assert r.liquidation is not None and r.liquidation["after_fills"]
    assert round(float(truth.trades.mae.iloc[0]), 2) == mae
    assert round(float(r.trades.mae.iloc[0]), 2) == mae


@pytest.mark.parametrize(
    ("low", "same", "worst"),
    [
        # Hasta 7 000 liquida los 3 BTC: en el backstop con el 1m y con la vela de 15m.
        (7_000.0, (4_680.00, (3.0, 7_155.29, True)), (-0.0265, -0.1580)),
        # Hasta 7 300 aguanta con los 3 BTC. La distancia a la liquidación sale negativa con la
        # vela de 15m aunque no liquida (D-3): cuenta al mínimo las posiciones de entre dos
        # fills, como en cualquier barra (docs/backtest.md, "Distancia a la liquidación").
        (7_300.0, (5_293.01, None), (0.0157, -0.1104)),
    ],
)
def test_the_way_to_the_liquidation_does_not_follow_the_order_of_the_fills(
    tmp_path: Path, low: float, same: tuple, worst: tuple[float, float]
) -> None:
    # A 5x (liquida a 8 101) y con dos compras a 8 400 y 8 200, una a cada lado de 8 301,02,
    # donde se desborda la clave de orden del motor: Nautilus iría antes a por la de 8 200
    # (docs/nautilus-2.md). El camino se decide por precio, antes del matching, y el módulo le
    # hace llenar antes la de 8 400 (`fill_earlier`): da lo mismo, y los fills llegan en orden.
    plan = ("BUY 1.00000;BUY 1.00000 @ 8400;BUY 1.00000 @ 8200",)
    truth, r = whole_and_gap(tmp_path, plan, (10_000.0, 10_000.0, low, low), [10_000.0, low], 5)
    assert limit_prices(truth) == limit_prices(r) == [8_400.0, 8_200.0]
    for run in (truth, r):
        equity, closing = ended(run)
        assert (equity, closing and closing[:3]) == same
    distances = [round(float(run.equity.liq_distance_worst.min()), 4) for run in (truth, r)]
    assert tuple(distances) == worst
    assert r.trades.mae.iloc[0] == pytest.approx(truth.trades.mae.iloc[0], abs=0.01)


@pytest.mark.parametrize(
    ("low", "same"),
    [
        # Hasta 5 000 liquida por el camino, en el backstop. Antes liquidaba 4,21973 BTC (a
        # 6 776,69) en vez de 3,71287, sin que nada avisara.
        (5_000.0, (0.00, (3.71287, 6_615.20, True))),
        # Hasta 7 000 aguanta. Antes, con la vela: 1 180,63, 453 peor que con el 1m.
        (7_000.0, (1_633.40, None)),
    ],
)
def test_the_margin_goes_to_the_limits_of_a_bar_in_the_order_of_their_prices(
    tmp_path: Path, low: float, same: tuple
) -> None:
    # Cayi, m-4 = a (2026-12-07; revisor de Inc-9 e Inc-7, m-4). Cross a 5x con 2 BTC y dos
    # compras de 1,5 BTC a 8 400 y 8 200, una a cada lado de 8 301,02, donde se desborda la
    # clave de orden del motor: Nautilus iría antes a por la de 8 200 (docs/nautilus-2.md).
    # El precio pasó antes por 8 400: esa cabe entera, y de la de 8 200 solo caben 0,21287
    # (`marginCanceled`). Antes el margen se repartía en el orden del motor: la de 8 200
    # entera y 0,71973 de la de 8 400.
    plan = ("BUY 2.00000;BUY 1.50000 @ 8400;BUY 1.50000 @ 8200",)
    candle = (10_000.0, 10_000.0, low, low)
    truth, r = whole_and_gap(tmp_path, plan, candle, [10_000.0, low], 5, "cross")
    for run in (truth, r):
        limits = run.fills[run.fills.order_type == "LIMIT"]
        filled = dict(zip(limits.price, limits.quantity, strict=True))
        assert filled == pytest.approx({8_400.0: 1.5, 8_200.0: 0.21287})
        assert run.extra_metrics["orders_margin_canceled"] == 1
        equity, closing = ended(run)
        assert (equity, closing and closing[:3]) == same
    assert limit_prices(r) == [8_400.0, 8_200.0]  # y llegan en el orden de los precios
    assert r.trades.mae.iloc[0] == pytest.approx(truth.trades.mae.iloc[0], abs=0.01)


def test_any_bar_shares_the_margin_in_the_order_of_the_prices(tmp_path: Path) -> None:
    # No es solo del modo de incubación: lo mismo en una barra de ejecución de un backtest de
    # siempre que cruza las dos compras.
    rows = [(10_000.0,) * 4, (10_000.0, 10_000.0, 7_000.0, 7_000.0)]
    plan = ("BUY 2.00000;BUY 1.50000 @ 8400;BUY 1.50000 @ 8200",)
    r = orders_run(ohlc_catalog(tmp_path, rows), plan, leverage=5)
    limits = r.fills[r.fills.order_type == "LIMIT"]
    filled = dict(zip(limits.price, limits.quantity, strict=True))
    assert filled == pytest.approx({8_400.0: 1.5, 8_200.0: 0.21287})
    assert limit_prices(r) == [8_400.0, 8_200.0]
    assert r.extra_metrics["orders_margin_canceled"] == 1 and r.liquidation is None


@pytest.mark.parametrize("far", [0, 7])
def test_two_limits_at_the_same_price_fill_in_the_order_they_were_sent(
    tmp_path: Path, far: int
) -> None:
    # Revisor de M-1, m-1. Cross a 5x con 2 BTC y dos compras a 9 900, de 1,47 y de 1,48, con
    # el margen justo: la primera cabe entera y de la segunda, 1,47384 (`marginCanceled`). A
    # igual precio va antes la más antigua, como en Hyperliquid. Antes iban por el texto del
    # id: con siete límites lejanas delante son la …-9 y la …-10, la …-10 iba primero, se
    # llenaba entera la nueva y la recortada era la antigua.
    waiting = "".join(f"BUY 0.00100 @ {5_000 + i};" for i in range(far))
    plan = (f"BUY 2.00000;{waiting}BUY 1.47000 @ 9900;BUY 1.48000 @ 9900",)
    candle = (10_000.0, 10_000.0, 9_600.0, 9_600.0)
    truth, r = whole_and_gap(tmp_path, plan, candle, [10_000.0, 9_600.0], 5, "cross")
    for run in (truth, r):
        orders = run.tables["orders"]
        (old,) = orders[orders.quantity == 1.47].itertuples()
        (new,) = orders[orders.quantity == 1.48].itertuples()
        ids = (str(old.client_order_id), str(new.client_order_id))
        assert [i.rsplit("-", 1)[1] for i in ids] == [str(far + 2), str(far + 3)]
        assert (old.filled_qty, old.status) == (1.47, "FILLED")
        assert new.filled_qty == pytest.approx(1.47384)
        assert new.margin_canceled == pytest.approx(0.00616)
        limits = run.fills[run.fills.order_type == "LIMIT"]
        assert list(limits.quantity) == pytest.approx([1.47, 1.47384])  # y llegan en ese orden
        assert ended(run) == (8_303.48, None)


@pytest.mark.parametrize(
    ("low", "same"),
    [
        # Aguanta. Antes, con la vela: 2,37 más.
        (7_650.0, (11_303.51, None)),
        # Antes la vela liquidaba el largo nacido a 8 400 (a 7 657,40): 22,99 menos.
        (7_600.0, (11_273.51, None)),
        (7_480.0, (11_201.51, None)),
        # Liquida en el backstop el largo nacido a 8 200, y pierde sus 492 de margen, enteros
        # (hasta el 2026-12-27, menos los 0,98 de comisión: 11 142,49). Antes, con la vela: más.
        (7_440.0, (11_141.51, (0.6, 7_442.02, True))),
    ],
)
def test_a_position_that_turns_between_two_limits_opens_at_the_price_of_the_second(
    tmp_path: Path, low: float, same: tuple
) -> None:
    # Revisor de la forma 2, M-2. Isolated a 10x, un corto de 1 BTC y dos compras de 0,8 a 8 400
    # y 8 200, una a cada lado de 8 301,02, donde se desborda la clave de orden del motor. La
    # de 8 400 reduce el corto a 0,2 y la de 8 200 le da la vuelta: el largo de 0,6 nace a
    # 8 200 y liquida a 7 473,42. El motor iba antes a por la de 8 200, y el largo nacía a
    # 8 400 (liquidaba a 7 657,40) sin que nada avisara. Ahora el módulo le hace llenar antes
    # la que el precio cruzó antes (`fill_earlier`), y los fills llegan en ese orden.
    plan = ("SELL 1.00000;BUY 0.80000 @ 8400;BUY 0.80000 @ 8200",)
    candle = (10_000.0, 10_000.0, low, low)
    points = [10_000.0, 8_450.0, 8_350.0, 8_150.0, low]  # el 1m las llena en minutos distintos
    truth, r = whole_and_gap(tmp_path, plan, candle, points, 10)
    for run in (truth, r):
        equity, closing = ended(run)
        assert (equity, closing and closing[:3]) == same
        assert limit_prices(run) == [8_400.0, 8_200.0]
        assert list(run.trades.side) == ["short", "long"]
        assert run.trades.entry_px.iloc[-1] == 8_200.0


@pytest.mark.parametrize(
    ("low", "gap"),
    [
        # Entre el precio de liquidación de los 16 BTC (9 494,87) y el de su backstop
        # (9 454,98): igual que el 1m, y que antes (la apertura sola aguantaba hasta 9 456,03).
        (9_470.0, (1_830.61, (16.0, 9_494.87, False, True))),
        # Bajo el del backstop: se supone que se quedó con todo (D-1). Antes liquidaba 15 BTC a
        # mercado, a 9 456,03 (1 709,18): en cross una compra acerca la liquidación.
        (9_440.0, (0.00, (16.0, 9_454.98, True, True))),
    ],
)
def test_in_cross_the_limits_on_the_way_bring_the_liquidation_closer(
    tmp_path: Path, low: float, gap: Ended
) -> None:
    # Cross a 20x con 15 BTC y una compra de 1 BTC a 9 950, que aún cabe por margen.
    plan = ("BUY 15.00000;BUY 1.00000 @ 9950",)
    candle = (10_000.0, 10_000.0, low, low)
    truth, r = whole_and_gap(tmp_path, plan, candle, [10_000.0, low], 20, "cross")
    assert ended(truth) == (1_830.61, (16.0, 9_494.87, False, False))
    assert ended(r) == gap and limit_prices(r) == [9_950.0]


@pytest.mark.parametrize(
    ("high", "whole", "gap"),
    [
        (11_000.0, (8_293.95, None), (8_293.95, None)),
        (
            11_100.0,
            (8_235.68, (-2.0, 11_024.18, False, False)),
            (7_970.00, (-2.0, 11_069.73, True, True)),
        ),
    ],
)
def test_a_short_fills_the_sales_on_the_way_up_to_its_liquidation(
    tmp_path: Path, high: float, whole: Ended, gap: Ended
) -> None:
    # El espejo: corto de 1 BTC a 10x (liquida a 10 864) y una venta de 1 BTC a 10 300, que
    # aleja la liquidación a 11 027.
    plan = ("SELL 1.00000;SELL 1.00000 @ 10300",)
    candle = (10_000.0, high, 10_000.0, high)
    truth, r = whole_and_gap(tmp_path, plan, candle, [10_000.0, high], 10)
    assert (ended(truth), ended(r)) == (whole, gap)
    assert limit_prices(r) == [10_300.0]


def test_a_candle_that_opens_below_the_liquidation_price_fills_the_limits_it_jumped(
    tmp_path: Path,
) -> None:
    # La vela abre con salto en 9 000, bajo la compra de 9 700 y bajo el precio de liquidación
    # de la apertura (9 114), y baja a 8 950. La límite se llena a su precio, como siempre que
    # una barra la salta, y los 2 BTC liquidan a su precio (8 980,23), que queda bajo la
    # apertura. Antes: 1 BTC en la apertura, 9 000,00.
    plan = ("BUY 1.00000;BUY 1.00000 @ 9700",)
    candle = (9_000.0, 9_000.0, 8_950.0, 8_950.0)
    truth, r = whole_and_gap(tmp_path, plan, candle, [9_000.0, 8_950.0], 10)
    assert ended(truth) == (8_246.42, (2.0, 8_980.23, False, False))
    assert ended(r) == (8_246.42, (2.0, 8_980.23, False, True))


def test_a_limit_on_the_way_that_only_fits_in_part_fills_what_fits(tmp_path: Path) -> None:
    # La previsión del camino recorta por margen igual que el fill. Cross a 20x con 15 BTC y una
    # compra de 4,8 BTC a 9 950: al llegar ahí la equity ya solo da para 3,45 (`marginCanceled`).
    plan = ("BUY 15.00000;BUY 4.80000 @ 9950",)
    candle = (10_000.0, 10_000.0, 9_400.0, 9_400.0)
    truth, r = whole_and_gap(tmp_path, plan, candle, [10_000.0, 9_400.0], 20, "cross")
    for run in (truth, r):
        assert run.extra_metrics["orders_margin_canceled"] == 1
        assert run.fills.quantity.iloc[1] == pytest.approx(3.45728)
        liq = run.liquidation
        assert liq is not None and liq["position"] == pytest.approx(18.45728)
    # Con el 1m liquida a mercado; la vela de 15m llega al precio del backstop (D-1).
    assert ended(truth) == (2_129.01, (18.45728, 9_572.43, False, False))
    assert ended(r) == (0.00, (18.45728, 9_532.21, True, True))


@pytest.mark.parametrize("open_px", [10_000.0, 10_050.0])
def test_a_limit_that_expires_fails_the_run_saying_so(tmp_path: Path, open_px: float) -> None:
    # Revisor de M-1, m-2. Hyperliquid no tiene límites con caducidad (GTD), y el motor caduca
    # las suyas al acabar cada tick, cosa que el camino de la barra no prevé. 1 BTC y una venta
    # post-only a 10 100 que caduca en el minuto 70, dentro de la vela de 15m de un hueco (de
    # 60 a 75) que sube a 10 200. Abriendo en 10 000 se llenaba aunque ya había caducado
    # (10 093,98); con salto, en 10 050, caducaba en la apertura y el run fallaba en
    # `check_way` ("the engine did not fill what was foreseen"). Ahora falla diciendo por qué.
    candle = (open_px, 10_200.0, 10_000.0, 10_150.0)
    quarters = [flat(10_000.0)] * 4 + [candle] + [flat(10_150.0)] * 7
    minutes = {m: flat(10_000.0 if m < 60 else 10_150.0) for m in range(180) if not 60 <= m < 75}
    plan = ("BUY 1.00000;SELL 1.00000 @ 10100 70",)
    cfg = quarters_config(quarters_catalog(tmp_path, quarters, minutes), plan, 5)
    with pytest.raises(NotImplementedError, match="LIMIT with time in force GTD"):
        incubation_run(cfg)
    lasting = quarters_config(cfg.data.catalog, ("BUY 1.00000;SELL 1.00000 @ 10100",), 5)
    assert incubation_run(lasting).fills.price.iloc[-1] == 10_100.0  # sin caducidad, se llena


def test_a_way_to_the_liquidation_the_engine_does_not_follow_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Si el motor no llena lo previsto, las demás límites se habrían quedado sin llenar por
    # nada: el run falla en vez de seguir. Aquí se le hace prever 1 BTC más del que llenará.
    foreseen = venue.HyperliquidModule.worse_way

    def another(self: venue.HyperliquidModule, bar: Bar) -> venue.Way | None:
        way = foreseen(self, bar)
        more = way and dataclasses.replace(way.position, qty=way.position.qty + 1)
        return way and way._replace(position=more)

    monkeypatch.setattr(venue.HyperliquidModule, "worse_way", another)
    plan = ("BUY 1.00000;BUY 1.00000 @ 9700",)
    with pytest.raises(RuntimeError, match="the engine did not fill what was foreseen"):
        whole_and_gap(tmp_path, plan, (10_000.0, 10_000.0, 8_900.0, 8_900.0), [10_000.0], 10)


def test_a_bar_that_turns_the_position_twice_and_liquidates_marks_the_last_one(
    tmp_path: Path,
) -> None:
    # Isolated a 10x: 1 BTC; una venta de 1,5 a 10 010 le da la vuelta (corto de 0,5) y una
    # compra de 8 a 8 970 se la vuelve a dar (largo de 7,5), que no aguanta 8 100. Con la vela
    # de 15m, las dos últimas posiciones se abren en el mismo instante, y la liquidada es la
    # larga. Antes la marcada era la corta, y el run de la vela fallaba al cuadrar las comisiones
    # ("costs are split wrongly"). Con el 1m se abren en minutos distintos y ya salía bien. Es
    # el camino peor de los dos: bajando primero liquidaba 1 BTC, sin giros (9 000,00). El largo
    # pierde sus 6 727,50 de margen, sin los 10,76 de comisión que hasta el 2026-12-27 le quitaba
    # la vuelta (3 795,75).
    plan = ("BUY 1.00000;SELL 1.50000 @ 10010;BUY 8.00000 @ 8970",)
    candle = (10_000.0, 10_020.0, 8_100.0, 8_100.0)
    truth, r = whole_and_gap(tmp_path, plan, candle, [10_000.0, 10_020.0, 8_100.0], 10)
    assert ended(truth) == (3_784.98, (7.5, 8_140.84, True, False))
    assert ended(r) == (3_784.98, (7.5, 8_140.84, True, True))
    for run in (truth, r):
        trades = run.trades
        assert list(trades.side) == ["long", "short", "long"]
        assert list(trades.liquidated) == [False, False, True]
        assert trades.quantity.iloc[-1] == 7.5 and trades.exit_px.iloc[-1] == pytest.approx(
            8_140.84, abs=0.01
        )
    # La MAE de cada posición del camino, hasta donde llegó con ella: el largo de 1 BTC solo
    # subió, el corto vio el máximo (10 020) y el largo de 7,5, su liquidación.
    assert [round(float(mae), 2) for mae in r.trades.mae] == [0.00, -5.00, -6_218.70]


# La forma 2: dentro de una barra se recorren a mano los dos
# caminos posibles, subiendo primero y bajando primero, y vale el que deja menos equity. Cada
# caso, con el 1m por los dos caminos: `worse` es el que elige la vela.
@pytest.mark.parametrize(
    ("plan", "candle", "leverage", "mode", "worse", "better", "gap"),
    [
        # (a) Cross: un largo con una compra debajo y una venta encima. Bajando primero, la
        # compra acerca la liquidación y la venta ya no llega. Antes la vela subía primero,
        # vendía 5 BTC y aguantaba: 4 393,47.
        (
            "BUY 15.00000;BUY 1.00000 @ 9950;SELL 5.00000 @ 10050",
            (10_000.0, 10_100.0, 9_470.0, 9_470.0),
            20,
            "cross",
            [10_000.0, 9_470.0, 10_100.0, 9_470.0],
            [10_000.0, 10_100.0, 9_470.0],
            (1_830.61, (16.0, 9_494.87, False, True)),
        ),
        # (a) Lo mismo con la vela abriendo con salto en 9 900, bajo la compra: se llena en la
        # apertura por los dos caminos.
        (
            "BUY 15.00000;BUY 1.00000 @ 9950;SELL 5.00000 @ 10050",
            (9_900.0, 10_100.0, 9_470.0, 9_470.0),
            20,
            "cross",
            [9_900.0, 9_470.0, 10_100.0, 9_470.0],
            [9_900.0, 10_100.0, 9_470.0],
            (1_830.61, (16.0, 9_494.87, False, True)),
        ),
        # (a) El peor de 300 grids al azar en cross (semilla 3120): antes, 16 025,81.
        (
            "BUY 5.15072;BUY 1.28768 @ 9803;BUY 1.28768 @ 9607;BUY 1.28768 @ 9410;"
            "BUY 1.28768 @ 9214;BUY 1.28768 @ 9017;BUY 1.28768 @ 8821;SELL 1.28768 @ 10197;"
            "SELL 1.28768 @ 10393;SELL 1.28768 @ 10590;SELL 1.28768 @ 10786",
            (10_000.0, 10_587.0, 8_507.0, 10_587.0),
            10,
            "cross",
            [10_000.0, 8_507.0, 10_587.0],
            [10_000.0, 10_587.0, 8_507.0, 10_587.0],
            (0.00, (7.72608, 8_683.19, True, True)),
        ),
        # (a) Con dos giros por el camino del motor: subiendo, una venta de 4 da la vuelta a los
        # 2 BTC y una compra de 17 se la vuelve a dar (15 BTC, que liquidan a 9 312,43). Bajando,
        # la compra llega antes: 19 BTC, en el backstop. Antes, 1 683,22.
        (
            "BUY 2.00000;SELL 4.00000 @ 10100;BUY 17.00000 @ 9900",
            (10_000.0, 10_200.0, 9_300.0, 9_300.0),
            20,
            "cross",
            [10_000.0, 9_300.0, 10_200.0, 9_300.0],
            [10_000.0, 10_200.0, 9_300.0],
            (0.00, (19.0, 9_464.89, True, True)),
        ),
        # (a) `marginCanceled` sin liquidación (semilla 3097 de los grids): bajando primero, la
        # compra de 9 847 no cabe y se cancela entera; subiendo primero, las ventas liberan
        # margen y cabe. El motor repite el camino de bajada: sirve a cada límite lo que cabe
        # por él. Antes, 12 187,77.
        (
            "BUY 15.86760;BUY 3.96690 @ 9962;BUY 3.96690 @ 9923;BUY 3.96690 @ 9885;"
            "BUY 3.96690 @ 9847;BUY 3.96690 @ 9808;SELL 3.96690 @ 10038;SELL 3.96690 @ 10077",
            (10_000.0, 10_102.0, 9_740.0, 10_102.0),
            20,
            "cross",
            [10_000.0, 9_740.0, 10_102.0],
            [10_000.0, 10_102.0, 9_740.0, 10_102.0],
            (11_182.07, None),
        ),
        # (a) Un corto en cross (semilla 4039 de 300 escenarios libres): para él lo peor es subir
        # primero, que es el orden del motor. Antes, 12 323,78: con la compra de abajo.
        (
            "SELL 8.82979;SELL 3.24225 @ 10167;BUY 7.66287 @ 9828",
            (10_000.0, 10_750.0, 9_769.0, 9_882.0),
            20,
            "cross",
            [10_000.0, 10_750.0, 9_769.0, 9_882.0],
            [10_000.0, 9_769.0, 10_750.0, 9_882.0],
            (1_561.65, (-12.07204, 10_735.32, False, True)),
        ),
        # (b) Isolated: subiendo primero, la venta reduce el largo, la compra de 9 700 aleja más la
        # liquidación de lo que queda y entra la grande de 8 970: aguanta, con 8,1 BTC. Antes la
        # vela bajaba primero y liquidaba 2 BTC en el backstop: 8 030,00.
        (
            "BUY 1.00000;SELL 0.90000 @ 10010;BUY 1.00000 @ 9700;BUY 7.00000 @ 8970",
            (10_000.0, 10_020.0, 8_300.0, 8_300.0),
            10,
            "isolated",
            [10_000.0, 10_020.0, 8_300.0],
            [10_000.0, 8_300.0, 10_020.0, 8_300.0],
            (3_732.28, None),
        ),
        # (b) Lo mismo con la venta reduce-only.
        (
            "BUY 1.00000;SELLRO 0.90000 @ 10010;BUY 1.00000 @ 9700;BUY 7.00000 @ 8970",
            (10_000.0, 10_020.0, 8_300.0, 8_300.0),
            10,
            "isolated",
            [10_000.0, 10_020.0, 8_300.0],
            [10_000.0, 8_300.0, 10_020.0, 8_300.0],
            (3_732.28, None),
        ),
        # (b) El peor de 900 escenarios libres en isolated (semilla 1256): antes, 5 836,32.
        (
            "BUY 1.04598;BUY 0.79888 @ 5682;BUY 0.26559 @ 7648;BUY 1.87160 @ 6266;"
            "SELL 0.43574 @ 10035;SELL 0.45849 @ 10184",
            (10_000.0, 10_268.0, 3_854.0, 3_854.0),
            3,
            "isolated",
            [10_000.0, 10_268.0, 3_854.0],
            [10_000.0, 3_854.0, 10_268.0, 3_854.0],
            (3_489.36, (3.08782, 4_315.35, True, True)),
        ),
        # (c) Sin posición en la apertura (D-2), a 25x: bajando, la compra de 9 900 sola liquida
        # antes de llegar a la de 9 500. Antes llenaba las dos, aguantaba y subía con ellas:
        # 10 597,09. (Sin ventas, los dos caminos son el mismo; con el 1m cambia solo si ve
        # el precio del backstop en el mismo minuto, D-1: 9 604,00 o 9 719,99.)
        (
            "BUY 1.00000 @ 9900;BUY 1.00000 @ 9500",
            (10_000.0, 10_000.0, 9_450.0, 10_000.0),
            25,
            "isolated",
            [10_000.0, 10_000.0, 9_450.0, 10_000.0],
            [10_000.0, 9_450.0, 10_000.0],
            (9_604.00, (1.0, 9_585.36, True, True)),
        ),
        # (c) Sin posición y con límites a los dos lados: subiendo, la venta de 10 100 abre un
        # corto que liquida antes de 10 500; bajando, la compra de 9 900, un largo que liquida
        # antes de 9 500. Vale el peor. Antes llenaba las cuatro y aguantaba: 11 194,00.
        (
            "BUY 1.00000 @ 9900;BUY 1.00000 @ 9500;SELL 1.00000 @ 10100;SELL 1.00000 @ 10500",
            (10_000.0, 10_560.0, 9_450.0, 10_000.0),
            25,
            "isolated",
            [10_000.0, 10_560.0, 9_450.0, 10_000.0],
            [10_000.0, 9_450.0, 10_560.0, 10_000.0],
            (9_596.00, (-1.0, 10_415.69, True, True)),
        ),
        # Subiendo, la venta de 20 da la vuelta al largo, y la de 10 233 queda más allá de la
        # liquidación del corto que deja (semilla 1869). Antes la llenaba y liquidaba 18 BTC,
        # peor que el 1m por los dos caminos: 8 811,02. Ahora, lo del 1m, con el backstop (D-1). El
        # corto pierde su margen inicial entero, 908,20: los 30,45 de comisión de la vuelta ya no
        # salen de él, y ese dinero se pagó igual (hasta el 2026-12-27, 9 714,31).
        (
            "BUY 16.60040;BUY 29.19759 @ 9728;BUY 14.56463 @ 9868;BUY 12.38859 @ 9755;"
            "SELL 20.21801 @ 10042;SELL 14.66748 @ 10233",
            (10_000.0, 10_278.0, 9_894.0, 10_278.0),
            40,
            "isolated",
            [10_000.0, 10_278.0, 9_894.0, 10_278.0],
            [10_000.0, 9_894.0, 10_278.0],
            (9_683.86, (-3.61761, 10_207.98, True, True)),
        ),
        # Las ventas de 10 137 y 10 440 quedan a los dos lados de 10 145,69, donde se desborda la
        # clave de orden del motor, y la de 10 137 da la vuelta al largo (semilla 11439 del
        # revisor de la forma 2, M-2). El motor iba antes a por la de 10 440: el corto nacía ahí
        # y liquidaba a 11 093,25, con 4 598,64, 913,11 mejor que el 1m. La vuelta paga 8,76 de
        # comisión, que hasta el 2026-12-27 salían del margen perdido (3 685,53).
        (
            "BUY 2.73959;SELL 3.46284 @ 10440;BUY 1.42958 @ 9313;SELL 5.76046 @ 10137;"
            "BUY 3.13229 @ 9019;SELL 4.72223 @ 10179",
            (10_000.0, 11_237.0, 9_014.0, 10_567.0),
            10,
            "isolated",
            [10_000.0, 11_237.0, 9_014.0, 10_567.0],
            [10_000.0, 9_014.0, 11_237.0, 10_567.0],
            (3_676.78, (-6.48371, 11_234.25, True, True)),
        ),
        # Lo mismo con las de 10 021 y 10 337 y el desborde de 10 145,69 (semilla 11214), sin
        # bajada. Antes el corto nacía a 10 337 y liquidaba (8 300,01); con el 1m, y ahora, nace
        # a 10 021 y aguanta.
        (
            "BUY 6.99441;SELL 9.61895 @ 10021;BUY 4.26126 @ 9560;SELL 11.35526 @ 10309;"
            "BUY 2.52928 @ 9865;SELL 8.05270 @ 10337",
            (10_000.0, 10_458.0, 10_000.0, 10_458.0),
            20,
            "isolated",
            [10_000.0, 10_458.0],
            [10_000.0, 10_458.0],
            (7_967.16, None),
        ),
        # Dos compras reduce-only a los dos lados de 8 301,02 (semilla 30110, M-3): el precio
        # pasa antes por la de 8 695, que reduce el corto en 0,85754, y a la de 7 918 solo le
        # quedan 0,24812 que reducir. Antes Nautilus las recortaba en su orden, al revés
        # (0,43564 y 0,67002): 11 775,01, 145,72 mejor que el 1m.
        (
            "SELL 1.10566;SELLRO 0.32562 @ 10783;BUYRO 0.43564 @ 7918;SELL 1.87620 @ 10419;"
            "BUYRO 0.85754 @ 8695;BUY 0.55489 @ 5826",
            (10_000.0, 10_000.0, 6_918.0, 10_000.0),
            3,
            "cross",
            [10_000.0, 6_918.0, 10_000.0],
            [10_000.0, 6_918.0, 10_000.0],
            (11_629.29, None),
        ),
        # Lo que sigue es bajar primero llenando compras y después ventas.
        # El motor va antes a por las ventas, y hasta `fill_earlier` no podía
        # repetirlo: valía su camino aunque fuera el mejor.
        # El espejo corto de (b), en isolated: bajando primero, la compra reduce el corto, la
        # venta de 10 300 aleja más la liquidación y entra la grande de 11 030, que subiendo primero
        # quedaba más allá de la liquidación. Antes, 7 970,00, liquidando 2 BTC a 11 069,73.
        (
            "SELL 1.00000;BUY 0.90000 @ 9990;SELL 1.00000 @ 10300;SELL 7.00000 @ 11030",
            (10_000.0, 11_700.0, 9_980.0, 11_700.0),
            10,
            "isolated",
            [10_000.0, 9_980.0, 11_700.0],
            [10_000.0, 11_700.0, 9_980.0, 11_700.0],
            (3_730.02, None),
        ),
        # `marginCanceled` en cross, sin liquidación por ningún camino (semilla 4031 de 300
        # escenarios libres): bajando primero, de la compra de 9 410 solo caben 4,2 BTC y el
        # resto se cancela; subiendo primero, las ventas liberan margen y cabe entera. Antes,
        # 17 269,61.
        (
            "BUY 7.52629;BUY 10.40017 @ 9410;BUY 9.27058 @ 9791;BUY 10.79841 @ 9419;"
            "BUY 6.45747 @ 9194;SELL 4.12910 @ 10051;SELL 10.27988 @ 10047",
            (10_000.0, 10_145.0, 9_222.0, 10_145.0),
            20,
            "cross",
            [10_000.0, 9_222.0, 10_145.0],
            [10_000.0, 10_145.0, 9_222.0, 10_145.0],
            (12_734.33, None),
        ),
        # Un largo en isolated con una venta encima y una compra grande debajo, a 9 119, justo
        # bajo el precio de liquidación del medio BTC que deja la venta (9 120,01; revisor de la
        # forma 2, M-1). Subiendo, ese medio BTC liquida y la compra ya no llega; bajando, entra
        # antes y la cuenta carga con 7,5 BTC. Antes, 9 522,75, liquidando 0,5 BTC.
        (
            "BUY 1.00000;BUY 7.00000 @ 9119;SELL 0.50000 @ 10050",
            (10_000.0, 10_100.0, 8_420.0, 8_420.0),
            10,
            "isolated",
            [10_000.0, 8_420.0, 10_100.0, 8_420.0],
            [10_000.0, 10_100.0, 8_420.0],
            (4_327.17, None),
        ),
    ],
)
def test_inside_a_bar_the_worse_of_its_two_ways_counts(
    tmp_path: Path,
    plan: str,
    candle: Ohlc,
    leverage: float,
    mode: str,
    worse: list[float],
    better: list[float],
    gap: Ended,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if "BUYRO" in plan:  # la de la semilla 30110
        without_the_cap(monkeypatch)
    truth, r = whole_and_gap(tmp_path / "worse", (plan,), candle, worse, leverage, mode)
    other, _ = whole_and_gap(tmp_path / "better", (plan,), candle, better, leverage, mode)
    assert ended(r) == gap
    # Nunca mejor que el 1m por ninguno de los dos caminos. Peor, solo por el backstop (D-1).
    assert ended(r)[0] <= ended(truth)[0] <= ended(other)[0]
    assert r.extra_metrics["limits_skipped"] == 0


@pytest.mark.parametrize(
    ("buy", "up_first", "down_first"),
    [
        (9_575.0, (9_304.95, (0.5, 9_575.17, False, False)), (4_609.47, None)),
        # Con la compra más arriba llegan los dos caminos, y dejan lo mismo.
        (9_700.0, (3_734.34, None), (3_734.34, None)),
        (9_600.0, (4_434.44, None), (4_434.44, None)),
    ],
)
def test_a_long_whose_worse_way_is_down_first_filling_both_sides_goes_down_first(
    tmp_path: Path, buy: float, up_first: Ended, down_first: Ended
) -> None:
    # Revisor de la forma 2, M-1, cerrado. 1 BTC comprado a 10 500
    # en isolated a 10x, con el precio ya en 10 000, una venta de 0,5 BTC a 10 050 y una compra
    # de 7 BTC más abajo. El BTC liquida a 9 574,41 y, vendida la mitad, la otra, que pagó su parte
    # de la comisión, a 9 575,17. Con la compra en 9 575, subiendo liquida medio BTC y la compra ya
    # no llega; bajando, la compra entra antes y la cuenta carga con 7,5 BTC: es lo peor, y llena
    # compras y después ventas. Antes valía el camino del motor, que va primero a por las ventas.
    # (Hasta el 2026-12-27 la pérdida de la venta salía del margen del medio BTC, que liquidaba ya a
    # 9 762,59: pasaba también con la compra en 9 700 y en 9 600.)
    plan = ("BUY 1.00000", "", f"BUY 7.00000 @ {buy:.0f};SELL 0.50000 @ 10050")
    candle = (10_000.0, 10_100.0, 8_950.0, 8_950.0)
    down, r = whole_and_gap(
        tmp_path / "down", plan, candle, [10_000.0, 8_950.0, 10_100.0, 8_950.0], 10, first=10_500.0
    )
    up, _ = whole_and_gap(
        tmp_path / "up", plan, candle, [10_000.0, 10_100.0, 8_950.0], 10, first=10_500.0
    )
    assert ended(r) == ended(down) == down_first
    assert ended(up) == up_first
    # Los fills llegan en el orden del camino elegido, y el motor llena todo lo que la barra cruza.
    assert limit_prices(down) == [buy, 10_050.0]
    if up_first != down_first:
        assert limit_prices(r) == limit_prices(down)
    assert r.extra_metrics["limits_skipped"] == 0


@pytest.mark.parametrize(
    ("less", "prices"), [(0.009, [10_050.0, 9_700.0]), (0.011, [9_700.0, 10_050.0])]
)
def test_down_first_counts_only_if_it_leaves_a_cent_less(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, less: float, prices: list[float]
) -> None:
    # El empate (`venue.TIE`). 1 BTC a 10x, una compra a 9 700 y una venta a 10 050, entre 10 100
    # y 9 000: ningún camino liquida, y los dos dejan la misma equity salvo el ruido de la coma
    # flotante. Aquí se le quita a la de bajar primero algo menos de un céntimo, y vale el
    # camino del motor (la venta antes); con algo más, bajar primero (la compra antes). Sin esa
    # tolerancia, el ruido decidía el orden en que la estrategia ve los fills: fallaban 12 de
    # los 39 runs del oráculo del grid.
    walk = venue.HyperliquidModule.walk

    def lower(
        self: venue.HyperliquidModule,
        bar: Bar,
        balance: float,
        position: margin.Position,
        orders: list[Order],
        high_first: bool,
        stop_fill: venue.StopFill = "model",
    ) -> venue.Way:
        way = walk(self, bar, balance, position, orders, high_first, stop_fill)
        return way if high_first else way._replace(equity=way.equity - less)

    monkeypatch.setattr(venue.HyperliquidModule, "walk", lower)
    plan = ("BUY 1.00000;BUY 1.00000 @ 9700;SELL 0.50000 @ 10050",)
    candle = (10_000.0, 10_100.0, 9_000.0, 10_100.0)
    _, r = whole_and_gap(tmp_path, plan, candle, [10_000.0, 10_100.0, 9_000.0, 10_100.0], 10)
    assert ended(r) == (10_468.29, None)
    assert limit_prices(r) == prices


@pytest.mark.parametrize("mode", ["isolated", "cross"])
@pytest.mark.parametrize(
    ("plan", "equity", "prices"),
    [
        # Un largo de 1 BTC desde la apertura: bajando, la compra lo deja en 4 y la reduce-only
        # vende 2; subiendo solo podía vender 1.
        (
            ("BUY 1.00000;SELLRO 2.00000 @ 10100;BUY 3.00000 @ 9900",),
            10_888.02,
            [9_900.0, 10_100.0],
        ),
        # Un corto de 1 BTC, con la reduce-only que quedó de un largo anterior: bajando, la
        # compra le da la vuelta (largo de 2) y la reduce-only lo cierra. Antes valía el camino
        # del motor, que iba a por ella con el corto leído: 10 682,05, 203,03 mejor.
        (
            ("BUY 1.00000;SELLRO 2.00000 @ 10100", "SELL 2.00000", "BUY 3.00000 @ 9900"),
            10_479.02,
            [9_900.0, 10_100.0],
        ),
        # Lo mismo sin posición: bajando, la compra abre un largo de 3 y la reduce-only vende
        # 2. Antes el motor la cancelaba, al ir a por ella sin posición: 10 886,55.
        (
            ("BUY 1.00000;SELLRO 2.00000 @ 10100", "SELL 1.00000", "BUY 3.00000 @ 9900"),
            10_683.52,
            [9_900.0, 10_100.0],
        ),
        # Y con una venta normal delante de la reduce-only: el motor va antes a por ella. Antes
        # valía su camino, 10 810,79 (revisor de M-1, "nada+venta").
        (
            (
                "BUY 1.00000;SELLRO 2.00000 @ 10100",
                "SELL 1.00000",
                "BUY 3.00000 @ 9900;SELL 0.50000 @ 10050",
            ),
            10_607.76,
            [9_900.0, 10_050.0, 10_100.0],
        ),
    ],
)
def test_a_reduce_only_sale_reduces_the_long_that_the_bar_itself_opens_going_down_first(
    tmp_path: Path, mode: str, plan: tuple[str, ...], equity: float, prices: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    without_the_cap(monkeypatch)
    # Cayi, RO-1 = b (2026-12-11; revisor de M-1, M-1). Una compra de 3 BTC a 9 900 y una venta
    # reduce-only de 2 a 10 100, con la vela entre 9 800 y 10 200, donde cierra: lo peor es
    # siempre bajar primero, porque la reduce-only vende más de lo que luego sube. El motor va
    # antes a por las ventas y lee la posición antes de pedir el libro: el módulo llena la
    # compra antes de que empiece la barra (`venue.fill_down_first`), y la reduce-only reduce
    # el largo que deja. Antes, sin un largo desde la apertura, valía el camino del motor.
    candle = (10_000.0, 10_200.0, 9_800.0, 10_200.0)
    down, r = whole_and_gap(tmp_path / "down", plan, candle, [10_000.0, 9_800.0, 10_200.0], 5, mode)
    up, _ = whole_and_gap(
        tmp_path / "up", plan, candle, [10_000.0, 10_200.0, 9_800.0, 10_200.0], 5, mode
    )
    assert ended(r) == ended(down) == (equity, None)
    assert ended(down)[0] < ended(up)[0]
    assert limit_prices(r) == limit_prices(down) == prices
    # Los fills de la vela llevan todos su instante, también los adelantados.
    limits = r.fills[r.fills.order_type == "LIMIT"]
    assert set(limits.ts_event) == {at(75)}
    orders = r.tables["orders"]
    reduce_only = orders[orders.price == 10_100.0].iloc[-1]
    assert (reduce_only.status, reduce_only.filled_qty) == ("FILLED", 2.0)
    assert r.extra_metrics["limits_skipped"] == 0


def test_a_reduce_only_purchase_of_a_short_the_bar_opens_needs_no_help(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    without_the_cap(monkeypatch)
    # El espejo: una compra reduce-only que quedó de un corto y una venta que abre otro en la
    # misma barra. Lo peor es bajar primero: la reduce-only llega sin posición, no reduce nada
    # y se cancela, y el corto de 3 BTC sube entero hasta el cierre. El motor lo repite solo:
    # sube primero, pero a por la compra no va hasta el mínimo, con el corto ya leído.
    plan = ("SELL 1.00000;BUYRO 2.00000 @ 9900", "BUY 1.00000", "SELL 3.00000 @ 10100")
    candle = (10_000.0, 10_200.0, 9_800.0, 10_200.0)
    down, r = whole_and_gap(tmp_path / "down", plan, candle, [10_000.0, 9_800.0, 10_200.0], 5)
    up, _ = whole_and_gap(tmp_path / "up", plan, candle, [10_000.0, 10_200.0, 9_800.0, 10_200.0], 5)
    assert ended(r) == ended(down) == (9_686.45, None)
    assert ended(up) == (10_283.48, None)
    assert limit_prices(r) == limit_prices(down) == [10_100.0]
    orders = r.tables["orders"]
    reduce_only = orders[orders.price == 9_900.0].iloc[-1]
    assert (reduce_only.status, reduce_only.filled_qty) == ("CANCELED", 0.0)


def test_positions_opened_and_closed_in_one_bar_keep_their_order_and_excursions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de la forma 2, m-4. Un corto de 1 BTC y una vela que abre con salto bajo una
    # compra de 2 (vuelta a largo), sube a una venta de 2 (vuelta a corto) y baja a otra compra
    # de 2 (vuelta a largo): el largo de 9 950 y el corto de 10 050 se abren y se cierran en el
    # mismo instante. Nautilus ordena su informe por apertura, cierre e id, y el id de una
    # posición cerrada acaba en un uuid4: salían en un orden o en el otro según el run (5 de 12),
    # y con ellas cruzados su MAE y su MFE. Aquí los uuid4 salen de mayor a menor, que es el
    # orden que antes las cruzaba siempre.
    serial = itertools.count()
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=2**100 - next(serial)))
    plan = ("SELL 1.00000;BUY 2.00000 @ 9950;SELL 2.00000 @ 10050;BUY 2.00000 @ 9850",)
    candle = (9_900.0, 10_100.0, 9_800.0, 9_900.0)
    _, r = whole_and_gap(tmp_path, plan, candle, [9_900.0, 10_100.0, 9_800.0, 9_900.0], 5, "cross")
    trades = r.trades
    assert list(trades.side) == ["short", "long", "short", "long"]
    assert list(trades.entry_px) == [10_000.0, 9_950.0, 10_050.0, 9_850.0]
    # Cada una contra el peor precio de la barra para ella (ante la duda, fue a lo peor con
    # cada una) y, a favor, hasta el fill que la cerró: el largo de 9 950, el mínimo (9 800) y
    # la venta de 10 050; el corto de 10 050, el máximo (10 100) y la compra de 9 850.
    assert [round(float(mae), 2) for mae in trades.mae] == [-100.0, -150.0, -50.0, -50.0]
    assert [round(float(mfe), 2) for mfe in trades.mfe] == [100.0, 100.0, 200.0, 50.0]
    assert list(trades.closed) == [True, True, True, False]


def test_the_engine_goes_through_each_bar_high_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de la forma 2, m-1. `venue.walk` supone que el motor recorre cada barra en
    # apertura, máximo, mínimo y cierre: "subió primero" es su camino. Con
    # `bar_adaptive_high_low_ordering` iría antes al extremo más cercano a la apertura.
    # `runner.build_engine` lo pasa en False, y aquí se lee del exchange simulado de un run.
    seen: list[bool] = []
    pre_process = venue.HyperliquidModule.pre_process

    def watching(self: venue.HyperliquidModule, data: Data) -> None:
        seen.append(self.exchange.bar_adaptive_high_low_ordering)
        pre_process(self, data)

    monkeypatch.setattr(venue.HyperliquidModule, "pre_process", watching)
    runner.run(run_config(make_catalog(tmp_path, [10_000.0] * 5), leverage=1, exposure=1))
    assert seen and not any(seen)


def test_a_bar_whose_two_ways_hold_fills_all_it_crosses_as_before(tmp_path: Path) -> None:
    # Fuera del caso nada cambia: si ningún camino acaba liquidado y el del motor no es mejor,
    # el motor llena todo lo que la barra atraviesa, como siempre. 1 BTC a 10x, una compra a
    # 9 700 y una venta a 10 050, entre 10 100 y 9 000.
    plan = ("BUY 1.00000;BUY 1.00000 @ 9700;SELL 0.50000 @ 10050",)
    candle = (10_000.0, 10_100.0, 9_000.0, 10_100.0)
    up, r = whole_and_gap(tmp_path, plan, candle, [10_000.0, 10_100.0, 9_000.0, 10_100.0], 10)
    assert ended(up) == ended(r) == (10_468.29, None)
    assert limit_prices(r) == [10_050.0, 9_700.0]


@pytest.mark.parametrize(
    ("margin_mode", "high", "same"),
    [
        # Aguanta, con el corto de 2 BTC que dejó la venta de 3. Antes, 2,5 BTC: 10 190,22.
        ("cross", 10_150.0, (10_140.98, None)),
        # En isolated a 10x el corto de 2 BTC liquida a 22 110 / 2,025 = 10 918,52. Antes, el de 2,5
        # BTC liquidaba a 10 927,30, y con el máximo entre los dos la vela fallaba: el camino
        # preveía la liquidación, el motor llenaba la reduce-only y la posición aguantaba.
        ("isolated", 10_920.0, (8_294.11, (-2.0, 10_918.52, False))),
    ],
)
def test_a_reduce_only_limit_does_not_fill_once_the_position_has_turned(
    tmp_path: Path, margin_mode: str, high: float, same: tuple
) -> None:
    # Revisor de la forma 2, M-3. Un largo de 1 BTC, una venta de 3 a 10 050 que le da la vuelta
    # y una venta reduce-only de 0,5 a 10 100: cuando el precio llega a ella la posición ya es
    # corta, no reduce nada y se cancela (en Hyperliquid, `reduceOnlyCanceled`). Nautilus la
    # recortaba al tamaño de la posición sin mirar su lado, y ampliaba el corto a 2,5 BTC sin
    # comprobar margen, también con el 1m.
    plan = ("BUY 1.00000;SELL 3.00000 @ 10050;SELLRO 0.50000 @ 10100",)
    leverage = 5 if margin_mode == "cross" else 10
    close = 10_000.0 if margin_mode == "cross" else high
    candle = (10_000.0, high, 9_990.0, close)
    truth, r = whole_and_gap(
        tmp_path, plan, candle, [10_000.0, high, 9_990.0, close], leverage, margin_mode
    )
    for run in (truth, r):
        equity, closing = ended(run)
        assert (equity, closing and closing[:3]) == same
        assert limit_prices(run) == [10_050.0]
        orders = run.tables["orders"]
        reduce_only = orders[orders.price == 10_100.0].iloc[-1]
        assert (reduce_only.status, reduce_only.filled_qty) == ("CANCELED", 0.0)
        assert pd.isna(reduce_only.margin_canceled)
        assert run.extra_metrics["orders_margin_canceled"] == 0
        assert run.extra_metrics["limits_skipped"] == 0


@pytest.mark.parametrize(("qty", "status"), [("1.00000", "FILLED"), ("3.00000", "DENIED")])
def test_incubation_mode_starting_without_execution_bars(
    tmp_path: Path, qty: str, status: str
) -> None:
    # El run empieza sin 1m (llega desde las 00:40). El primer cierre se ejecuta con una plana:
    # el motor ve antes una barra de ejecución que una de la estrategia (antes ejecutaba con
    # las de la estrategia, sin que el módulo las vigilara), la curva empieza ahí, y una orden
    # que no cabe se deniega por margen (antes el run fallaba: no había precio con que
    # comprobarla). La 2.ª de 15m cabe entera: baja a 9 800 y llena dentro la límite de 9 900.
    quarters = [flat(10_000.0), (10_000.0, 10_000.0, 9_800.0, 9_950.0)] + [flat(9_950.0)] * 10
    minutes = {m: flat(9_950.0) for m in range(40, 180)}
    path = quarters_catalog(tmp_path, quarters, minutes)
    r = incubation_run(quarters_config(path, (f"BUY {qty};BUY 0.50000 @ 9900",)))
    orders = r.tables["orders"]
    assert list(orders.status) == [status, "FILLED"]
    limit = r.fills.iloc[-1]
    assert (limit.ts_event, limit.price) == (at(30), 9_900.0)
    if status == "FILLED":
        assert (r.fills.ts_event.iloc[0], r.fills.price.iloc[0]) == (at(15), 10_000.0)
    else:
        assert r.extra_metrics["orders_margin_rejected"] == 1
    first, second = r.equity.iloc[0], r.equity.iloc[1]
    assert (first.ts, first.price) == (at(15), 10_000.0)
    assert (second.ts, second.price) == (at(30), 9_950.0)
    assert gap_metrics(r) == (25, 15, 1, 10)  # de 00:30 a 00:40, sin vela que quepa


def test_incubation_mode_ending_without_execution_bars(tmp_path: Path) -> None:
    # El 1m se acaba a la 01:00 y la estrategia sigue hasta las 03:00: cada barra suya cabe
    # entera y se ejecuta con ella. La venta de la 01:30, a su cierre, y el funding de la 01:00 y
    # de las 02:00 se cobra a su hora (antes, si el 1m no volvía, no se cobraba).
    quarters = [flat(10_000.0)] * 4 + [flat(9_950.0)] * 8
    minutes = {m: flat(10_000.0) for m in range(60)}
    path = quarters_catalog(tmp_path, quarters, minutes, funding_rate=0.001)
    r = incubation_run(quarters_config(path, ("BUY 1.00000", "", "", "", "", "SELL 0.50000")))
    opened, sold = r.fills.itertuples()
    assert (sold.ts_event, sold.price) == (at(90), 9_950.0)
    assert [(f.ts, f.position, f.price) for f in r.funding.itertuples()] == [
        (T0 + pd.Timedelta("1h48ms"), 1.0, 10_000.0),
        (T0 + pd.Timedelta("2h48ms"), 0.5, 9_950.0),
    ]
    assert list(r.equity.ts) == [at(15 * k) for k in range(1, 13)]
    assert gap_metrics(r) == (120, 120, 0, 0)


def test_incubation_mode_at_the_edges_of_a_gap_executes_flat_at_the_close(tmp_path: Path) -> None:
    # Los bordes (E). Faltan los minutos de 00:55 a 01:20. La barra de la 01:00 baja a 9 880 en
    # sus últimos minutos y cierra a 9 950, pero no cabe entera en el hueco: su cierre se
    # ejecuta con una barra plana a 9 950. La de 01:15 sí cabe (9 950 -> 9 890 -> 9 920).
    # Medido antes de construirlo (sondas-inc4/test_probe_flat.py, Nautilus 1.231).
    quarters = (
        [flat(10_000.0)] * 3
        + [(10_000.0, 10_000.0, 9_880.0, 9_950.0), (9_950.0, 9_950.0, 9_890.0, 9_920.0)]
        + [flat(9_920.0)] * 7
    )
    minutes = {m: flat(10_000.0 if m < 60 else 9_920.0) for m in range(180) if not 55 <= m < 80}
    path = quarters_catalog(tmp_path, quarters, minutes, funding_rate=0.001)
    plan = (
        "BUY 1.00000;BUY 0.50000 @ 9960;BUY 0.50000 @ 9900",
        "",
        "",
        "SELL 0.30000;SELL 0.20000 @ 9975",
    )
    r = incubation_run(quarters_config(path, plan, leverage=3))
    opened, crossed, sold, later = r.fills.itertuples()  # cada orden, una vez
    # La límite que cruza el salto de la plana (10 000 -> 9 950) se llena a su precio.
    assert (crossed.order_type, crossed.ts_event, crossed.price) == ("LIMIT", at(60), 9_960.0)
    assert crossed.liquidity_side == "MAKER"
    # La de mercado de ese cierre, al cierre real y no al de antes del hueco.
    assert (sold.order_type, sold.ts_event, sold.price) == ("MARKET", at(60), 9_950.0)
    # La de 9 900 solo la tocó el mínimo de dentro de la barra de la 01:00, que la plana no
    # enseña: no se llena ahí. Sí en la vela del hueco, que baja a 9 890.
    assert (later.order_type, later.ts_event, later.price) == ("LIMIT", at(75), 9_900.0)
    curve = r.equity.set_index("ts")
    assert (curve.price[at(60)], curve.price[at(75)]) == (9_950.0, 9_920.0)
    # Una post-only nueva se acepta contra el precio real (contra el viejo, 10 000, también;
    # una de venta a 9 975 con el viejo en 10 000 se rechazaba).
    assert r.tables["orders"].set_index("price").status[9_975.0] == "ACCEPTED"
    first = r.funding.iloc[0]  # el de la 01:00:00.048, con la posición de tras ese cierre
    assert (first.position, first.price) == (1.2, 9_950.0)
    assert gap_metrics(r) == (25, 15, 1, 10)


def test_incubation_mode_without_the_closing_minute_fills_at_the_real_close(
    tmp_path: Path,
) -> None:
    # El caso de abajo (falta solo el 1m que cierra a la 01:15), en el modo de incubación: una
    # plana, y la venta se llena a 9 950. A 20x, una plana más allá del precio de liquidación
    # liquida ahí, a su precio.
    quarters = [flat(10_000.0)] * 4 + [(10_000.0, 10_000.0, 9_950.0, 9_950.0)] + [flat(9_950.0)] * 7
    minutes = {m: flat(10_000.0 if m < 74 else 9_950.0) for m in range(180) if m != 74}
    path = quarters_catalog(tmp_path, quarters, minutes)
    r = incubation_run(quarters_config(path, ("BUY 1.00000", "", "", "", "SELL 0.50000")))
    opened, sold = r.fills.itertuples()
    assert (sold.ts_event, sold.price) == (at(75), 9_950.0)
    assert r.equity.set_index("ts").price[at(75)] == 9_950.0
    assert gap_metrics(r) == (1, 0, 1, 1)

    quarters = [flat(10_000.0)] * 4 + [(10_000.0, 10_000.0, 9_000.0, 9_000.0)] + [flat(9_000.0)] * 7
    minutes = {m: flat(10_000.0 if m < 74 else 9_000.0) for m in range(180) if m != 74}
    path = quarters_catalog(tmp_path / "liquidated", quarters, minutes)
    r = incubation_run(quarters_config(path, ("BUY 15.00000",), leverage=20))
    liq = r.liquidation
    assert liq is not None and (liq["ts"], liq["price"]) == (at(75).value, 9_000.0)


def test_a_flat_bar_offers_the_volume_of_a_minute_not_of_its_strategy_bar(
    tmp_path: Path,
) -> None:
    # Revisor de Inc-4, m-1. Nautilus ofrece a una orden a mercado un cuarto del volumen de la
    # barra y llena el resto un tick peor. Con 20 de volumen por minuto y 300 por barra de 15m,
    # una venta de 8 BTC a la 01:15 se llena con su 1m en dos partes: 5 y, un tick peor, 3. Sin
    # ese 1m, la plana lleva el volumen medio por minuto de la barra de 15m (300 / 15) y da lo
    # mismo; con el de la barra entera ofrecía 75 y los 8 se llenaban a 9 950.
    quarters = [flat(10_000.0)] * 4 + [(10_000.0, 10_000.0, 9_950.0, 9_950.0)] + [flat(9_950.0)] * 7
    minutes = {m: flat(10_000.0 if m < 74 else 9_950.0) for m in range(180)}
    plan = ("BUY 10.00000", "", "", "", "SELL 8.00000")

    def sold(name: str, ones: dict[int, Ohlc], incubation: bool) -> list[tuple[float, float]]:
        series = {"15m": {15 * k: q for k, q in enumerate(quarters)}, "1m": ones}
        path = series_catalog(tmp_path / name, series, 4, volumes={"15m": 300.0, "1m": 20.0})
        cfg = quarters_config(path, plan, leverage=20)
        r = incubation_run(cfg) if incubation else runner.run(cfg)
        fills = r.fills[r.fills.ts_event == at(75)]
        return list(zip(fills.quantity, fills.price, strict=True))

    with_its_minute = sold("whole", minutes, incubation=False)
    assert with_its_minute == [(5.0, 9_950.0), (3.0, 9_949.99)]
    without = {m: candle for m, candle in minutes.items() if m != 74}
    assert sold("flat", without, incubation=True) == with_its_minute


def test_the_volume_of_a_flat_bar() -> None:
    # El de la barra de la estrategia repartido entre sus barras de ejecución, hacia abajo a
    # lotes enteros (0,00001 BTC, el de Hyperliquid) y nunca menos de uno.
    instrument = venue.sim_instrument(INST, run_config("unused", 1, 1))

    def mean(volume: str, share: Fraction) -> str:
        return str(runner.flat_volume(Quantity.from_str(volume), share, instrument))

    assert mean("300.000", Fraction(1, 15)) == "20.00000"
    assert mean("1000.000", Fraction(1, 15)) == "66.66666"  # hacia abajo, no 66.66667
    assert mean("300.000", Fraction(5, 15)) == "100.00000"  # exacto: ni 99.99999 ni de más
    assert mean("1234.567", Fraction(1, 240)) == "5.14402"
    assert mean("0.001", Fraction(1, 240)) == "0.00001"  # un lote: el motor no ofrece menos
    assert mean("0.000", Fraction(1, 15)) == "0.00001"


def test_incubation_mode_without_any_candle_executes_nothing(tmp_path: Path) -> None:
    # Sin ninguna vela, nada: ni barra, ni precio, ni orden. Faltan los minutos de 00:55 a
    # 01:35 y las barras de 15m de 01:15 y 01:30. La de la 01:00 está (su cierre, con una plana).
    series = {
        "15m": {15 * k: flat(10_000.0 if k < 4 else 9_950.0) for k in range(12) if k not in (4, 5)},
        "1m": {m: flat(10_000.0 if m < 60 else 9_950.0) for m in range(180) if not 55 <= m < 95},
    }
    path = series_catalog(tmp_path, series, 4, funding_rate=0.001)
    plan = ("BUY 1.00000;BUY 0.50000 @ 9980", "", "", "", "SELL 0.50000")
    r = incubation_run(quarters_config(path, plan))
    # La estrategia no recibe barra en el hueco y no decide: su quinta barra es la de la 01:45.
    opened, limit, sold = r.fills.itertuples()
    assert (sold.ts_event, sold.price) == (at(105), 9_950.0)
    # La límite de 9 980 no se llena en el hueco: lo hace el primer minuto que vuelve, que abre
    # ya por debajo (01:35 a 01:36).
    assert (limit.ts_event, limit.price) == (at(96), 9_980.0)
    # La curva no tiene filas de la 01:15 ni de la 01:30.
    assert list(r.equity.ts) == [at(15 * k) for k in range(1, 13) if k not in (5, 6)]
    # El funding de la 01:00 se cobra con la primera barra que vuelve, con la posición de
    # entonces (no cambió) y el último cierre conocido, el de la plana.
    first = r.funding.iloc[0]
    assert (first.ts, first.position, first.price) == (
        T0 + pd.Timedelta("1h48ms"), 1.0, 10_000.0,
    )  # fmt: skip
    assert gap_metrics(r) == (10, 0, 1, 40)  # `unwatched_minutes` solo mira las barras que hay


def fine_gap(
    path: Path,
    without: Sequence[int] = (),
    gap: range = range(55, 80),
    other: Mapping[int, Ohlc] | None = None,
) -> str:
    """Crea el catálogo del hueco de 00:55 a 01:20 con velas de 5m, además de las de 15m y 1m.

    Antes, plano a 10 000. En el hueco el precio baja a 9 800 entre la 01:05 y la 01:10 y cierra
    a 9 950 a la 01:15; después, plano a 9 950.

    :param without: las de 5m que no están, por los minutos de T0 a su apertura.
    :param gap: los minutos sin vela de 1m, igual.
    :param other: velas de 5m distintas, igual.
    """
    fives = {m: flat(10_000.0 if m < 60 else 9_950.0) for m in range(0, 180, 5)}
    fives |= {
        60: (10_000.0, 10_000.0, 9_910.0, 9_920.0),
        65: (9_920.0, 9_920.0, 9_800.0, 9_850.0),
        70: (9_850.0, 9_950.0, 9_850.0, 9_950.0),
    }
    fives |= other or {}
    quarters = [flat(10_000.0)] * 4 + [(10_000.0, 10_000.0, 9_800.0, 9_950.0)] + [flat(9_950.0)] * 7
    series = {
        "15m": {15 * k: q for k, q in enumerate(quarters)},
        "5m": {m: candle for m, candle in fives.items() if m not in without},
        "1m": {m: flat(10_000.0 if m < 60 else 9_950.0) for m in range(180) if m not in gap},
    }
    return series_catalog(path, series, 4, funding_rate=0.001)


@pytest.mark.parametrize(
    ("without", "filled_at", "by"),
    [
        # Las cinco de 5m caben enteras: la límite se llena en la que la atraviesa, a la 01:10.
        ((), 70, "5m: 25"),
        # Falta la 5m de 01:05 a 01:10 y la 15m está: la 15m sustituye a las otras dos de su
        # cuarto de hora, y nada queda sin ejecutar. La límite, dentro de ella.
        ((65,), 75, "5m: 10, 15m: 15"),
    ],
)
def test_incubation_mode_executes_a_gap_on_the_finest_candles_that_fit(
    tmp_path: Path, without: tuple[int, ...], filled_at: int, by: str
) -> None:
    # Inc-5 = a: la más fina que quepa entera. Dentro de una vela no se sabe el orden de sus
    # precios (vale el peor de sus dos caminos, y no siempre: docs/backtest.md, "Lo que no
    # cubre"), y con una de 5m eso son 5 minutos, no los 15 (o las 4 horas) de la barra de la
    # estrategia.
    plan = ("BUY 1.00000;BUY 0.50000 @ 9900", "", "", "", "SELL 0.50000")
    r = incubation_run(quarters_config(fine_gap(tmp_path, without), plan))
    opened, limit, sold = r.fills.itertuples()
    assert (limit.order_type, limit.ts_event, limit.price) == ("LIMIT", at(filled_at), 9_900.0)
    assert (sold.ts_event, sold.price) == (at(75), 9_950.0)
    # El cierre de la 01:00 lo cubre su 5m (de 00:55 a 01:00): sin plana, y nada sin ejecutar.
    assert gap_metrics(r) == (25, 25, 0, 0)
    assert r.warnings[0]["text"] == (
        f"25 minutes without a 1m bar: 25 executed on coarser candles ({by}) and 0 not "
        "executed; 0 strategy closes executed on a flat bar at their close"
    )
    first = r.funding.iloc[0]  # el de la 01:00, al llegar la vela siguiente, con su posición
    assert (first.ts, first.position, first.price) == (
        T0 + pd.Timedelta("1h48ms"), 1.0, 10_000.0,
    )  # fmt: skip


def test_incubation_mode_inside_a_long_strategy_bar_uses_the_finer_candles(
    tmp_path: Path,
) -> None:
    # Estrategia de 4h, de 04:00 a 12:00, con un hueco de 06:07 a 07:26 dentro de su segunda
    # barra, que no cabe en él: solo con la de la estrategia quedaría entero sin ejecutar. Con
    # las de 5m (el catálogo no tiene 15m, 30m ni 1h: no aportan, y no es un error) se ejecutan
    # 75 de sus 79 minutos, y la límite se llena en la de 06:25 a 06:30, que baja a 9 890.
    gap = range(367, 446)
    series = {
        "4h": {
            0: flat(10_000.0),
            240: (10_000.0, 10_000.0, 9_890.0, 10_000.0),
            480: flat(10_000.0),
        },
        "5m": {m: flat(10_000.0) for m in range(0, 720, 5)}
        | {385: (10_000.0, 10_000.0, 9_890.0, 10_000.0)},
        "1m": {m: flat(10_000.0) for m in range(720) if m not in gap},
    }
    path = series_catalog(tmp_path, series, 13)
    cfg = quarters_config(path, ("BUY 1.00000;BUY 0.50000 @ 9900",), bar="4h")
    with pytest.raises(runner.MissingData, match="max_unwatched_share"):
        runner.run(cfg)
    r = incubation_run(cfg)
    opened, limit = r.fills.itertuples()
    assert (opened.ts_event, opened.price) == (at(240), 10_000.0)
    assert (limit.ts_event, limit.price) == (at(390), 9_900.0)
    assert gap_metrics(r) == (79, 75, 0, 4)
    assert list(r.equity.ts) == [at(240), at(480), at(720)]


def test_the_data_hash_of_an_incubation_follows_the_candles_read_for_its_gaps(
    tmp_path: Path,
) -> None:
    plan = ("BUY 1.00000",)

    def bar_dirs(r: runner.Result) -> set[str]:
        return {d["path"].split("/")[-2] for d in r.data if "/bar/" in d["path"]}

    def minutes(*steps: int) -> set[str]:
        return {f"{INST.id}-{n}-MINUTE-LAST-EXTERNAL" for n in steps}

    base = incubation_run(quarters_config(fine_gap(tmp_path / "base"), plan))
    assert bar_dirs(base) == minutes(1, 5, 15)  # con hueco, también las de 5m
    # El resultado depende de las velas de 5m del tramo, también de las que no están y de las
    # que no llega a usar (la de 02:00 tiene sus 1m): todas van en la huella de lo leído.
    without = fine_gap(tmp_path / "without", without=[65])
    assert incubation_run(quarters_config(without, plan)).data_read_sha256 != base.data_read_sha256
    unused = fine_gap(tmp_path / "unused", other={120: (9_950.0, 9_960.0, 9_950.0, 9_950.0)})
    r = incubation_run(quarters_config(unused, plan))
    assert r.data_read_sha256 != base.data_read_sha256 and r.equity.equals(base.equity)
    # Sin huecos no se lee nada de más: lo mismo que el backtest de siempre, cifra a cifra.
    whole = quarters_config(fine_gap(tmp_path / "whole", gap=range(0)), plan)
    incubated, usual = incubation_run(whole), runner.run(whole)
    assert bar_dirs(incubated) == bar_dirs(usual) == minutes(1, 15)
    assert incubated.data == usual.data
    assert incubated.data_read_sha256 == usual.data_read_sha256
    assert incubated.equity.equals(usual.equity) and gap_metrics(incubated) == (0, 0, 0, 0)


GRID = "cayiforge.strategies.grid_neutral:GridNeutral"
WALK_GAP = range(127, 203)  # sin los minutos que cierran de 02:08 a 03:23


def walk(seed: int, sd: float, pushes: Mapping[range, float] | None = None) -> pd.DataFrame:
    """Crea 8 horas de velas de 1m desde T0: un paseo al azar que empieza en 10 000.

    Cada vela abre en el cierre de la anterior y lleva 20 de volumen.

    :param sd: la desviación del paso de cada minuto, en USD.
    :param pushes: lo que se suma al paso de cada minuto de unos tramos (minutos desde T0).
    """
    rng = np.random.default_rng(seed)
    steps = rng.normal(0, sd, 480)
    for minutes, push in (pushes or {}).items():
        steps[list(minutes)] += push
    closes = np.round(10_000 + np.cumsum(steps), 2)
    opens = np.concatenate([[10_000.0], closes[:-1]])
    wicks = np.abs(rng.normal(0, sd / 2, (2, 480)))
    return pd.DataFrame(
        {
            "open": opens,
            "high": np.round(np.maximum(opens, closes) + wicks[0], 2),
            "low": np.round(np.minimum(opens, closes) - wicks[1], 2),
            "close": closes,
            "volume": 20.0,
        },
        index=pd.date_range(T0, periods=480, freq="1min"),
    )


def walk_catalog(
    path: Path, one: pd.DataFrame, gap: range, coarse: Mapping[str, range | None]
) -> str:
    """Crea el catálogo de un paseo (`walk`) con un hueco en el 1m.

    :param gap: los minutos sin vela de 1m, por los que van de T0 a su apertura.
    :param coarse: los intervalos más gruesos que hay, agregados del 1m entero (lo que pasó en
        el hueco); de cada uno faltan las velas que abren en su rango, igual (None: ninguna).
    """
    catalog = ParquetDataCatalog(str(path))
    catalog.write_data([INST])
    kept = one[[m not in gap for m in range(len(one))]]
    catalog.write_data(candles_to_bars(kept, INST, INTERVALS["1m"]))
    for name, without in coarse.items():
        candles = resample(one, INTERVALS[name])
        opens = (pd.DatetimeIndex(candles.index) - T0) // pd.Timedelta("1min")
        candles = candles[[m not in (without or ()) for m in opens]]
        catalog.write_data(candles_to_bars(candles, INST, INTERVALS[name]))
    hours = pd.date_range(T0, periods=len(one) // 60 + 1, freq="1h") + pd.Timedelta("48ms")
    catalog.write_data(
        [
            FundingRateUpdate(
                instrument_id=HL, rate=Decimal("0.0001"), interval=60, ts_event=ts, ts_init=ts
            )
            for ts in hours.as_unit("ns").asi8
        ]
    )
    return str(path)


def grid_config(path: str, leverage: float = 3, **params: float) -> config.RunConfig:
    """Construye la config de GridNeutral sobre barras de 15m, ejecutada en 1m y en isolated.

    Una rejilla de 9 700 a 10 300 con un nivel cada 50 y el stop a un paso del rango, salvo lo
    que cambie `params`.
    """
    cfg = run_config(path, leverage, 1, execution_bar="1m")
    grid = {
        "lower": 9_700.0,
        "upper": 10_300.0,
        "levels": 13,
        "budget": 10_000.0,
        "leverage": float(leverage),
        "stop_k": 1.0,
    }
    return dataclasses.replace(
        cfg,
        data=dataclasses.replace(cfg.data, bar="15m"),
        account=dataclasses.replace(cfg.account, margin_mode="isolated"),
        strategy=config.Strategy(GRID, grid | params),
    )


def sane_grid_run(r: runner.Result) -> None:
    """Comprueba lo que cumple el run de una rejilla: ningún fill de más, y cada uno a su precio."""
    orders = r.tables["orders"].set_index("client_order_id")
    fills = r.fills[r.fills.order_type != "LIQUIDATION"]
    # Ninguna orden se llena por más de lo que pedía.
    filled = fills.groupby("client_order_id").quantity.sum()
    assert (filled.to_numpy() <= orders.quantity[filled.index].to_numpy() + 1e-9).all()
    # Cada límite, una sola vez, a su precio y como maker; ninguna atravesada se queda sin llenar.
    limits = fills[fills.order_type == "LIMIT"]
    assert not limits.client_order_id.duplicated().any()
    assert (limits.price.to_numpy() == orders.price[limits.client_order_id].to_numpy()).all()
    assert (limits.liquidity_side == "MAKER").all()
    assert r.extra_metrics["limits_skipped"] == 0
    # La posición de cada fila de la curva es la suma de los fills hasta ella.
    signed = r.fills.quantity.where(r.fills.order_side == "BUY", -r.fills.quantity)
    for row in r.equity.itertuples():
        assert signed[r.fills.ts_event <= row.ts].sum() == pytest.approx(row.position, abs=1e-7)


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
def test_incubation_mode_with_a_grid_in_a_gap(tmp_path: Path, seed: int) -> None:
    # Sonda `g1` del revisor de Inc-4 (m-5): los demás tests del modo usan órdenes fijas.
    # GridNeutral sobre cinco paseos de 8 horas, con un hueco de 76 minutos.
    one = walk(seed, sd=12.0)
    both = {"5m": None, "15m": None}
    whole = grid_config(walk_catalog(tmp_path / "whole", one, range(0), both))
    truth, same = runner.run(whole), incubation_run(whole)
    sane_grid_run(truth)
    # Sin huecos, el modo da lo que el backtest de siempre, tabla a tabla, y solo añade sus
    # cuatro métricas.
    for name in ("equity", "fills", "funding", "trades"):
        assert getattr(truth, name).equals(getattr(same, name)), name
    assert truth.tables["orders"].equals(same.tables["orders"])
    assert (truth.data, truth.data_read_sha256) == (same.data, same.data_read_sha256)
    assert same.warnings == truth.warnings
    assert same.extra_metrics == truth.extra_metrics | {
        "incubation": True,
        "gap_minutes_coarse": 0,
        "gap_closes_flat": 0,
        "gap_minutes_unexecuted": 0,
    }

    def end(r: runner.Result) -> tuple[int, float, float]:
        return len(r.fills), r.equity.equity.iloc[-1], r.funding.payment.sum()

    # Con velas de 5m en el hueco: las 14 que caben (70 de 76 minutos), y acaba como con el 1m
    # entero, también el funding.
    fives = grid_config(walk_catalog(tmp_path / "fives", one, WALK_GAP, both))
    with pytest.raises(runner.MissingData, match="bars without"):
        runner.run(fives)  # el backtest de siempre se niega
    r = incubation_run(fives)
    sane_grid_run(r)
    assert gap_metrics(r) == (76, 70, 0, 6)
    assert end(r) == pytest.approx(end(truth), abs=1e-6)
    # Con solo las de 15m: las cuatro que caben, una plana a las 02:15 y 16 minutos sin ejecutar.
    quarters = walk_catalog(tmp_path / "quarters", one, WALK_GAP, {"15m": None})
    r = incubation_run(grid_config(quarters))
    sane_grid_run(r)
    assert gap_metrics(r) == (76, 60, 1, 16)
    # Sin las de 15m del hueco tampoco, nada se ejecuta ahí: ni un fill hasta que vuelve el 1m.
    # `unwatched_minutes` da 0: solo mira dentro de las barras de la estrategia que hay.
    nothing = walk_catalog(tmp_path / "nothing", one, WALK_GAP, {"15m": range(120, 210)})
    r = incubation_run(grid_config(nothing))
    sane_grid_run(r)
    assert gap_metrics(r) == (0, 0, 0, 76)
    assert not r.fills.ts_event.between(at(128), at(203)).any()


def test_incubation_mode_stops_a_grid_inside_a_gap_at_the_real_close(tmp_path: Path) -> None:
    # Sonda `g2`. Dentro del hueco el precio cae 500, bajo el stop de la rejilla (9 650), y se
    # queda: la rejilla para en el primer cierre de 15m por debajo, a las 02:30, y su cierre a
    # mercado va al cierre real de esa vela, no al último precio de antes del hueco.
    one = walk(7, sd=4.0, pushes={range(130, 150): -25.0})
    before, real = one.close.iloc[126], one.close.iloc[149]
    assert real == 9_405.62 and before - real > 400
    for name, coarse in (("fives", {"5m": None, "15m": None}), ("quarters", {"15m": None})):
        path = walk_catalog(tmp_path / name, one, WALK_GAP, coarse)
        r = incubation_run(grid_config(path, leverage=2))
        sane_grid_run(r)
        m = r.extra_metrics
        assert (m["grid_stopped"], m["grid_stop_reason"]) == (True, "out of range")
        assert pd.Timestamp(m["grid_stop_ts"]) == at(150)
        (closing,) = r.fills[r.fills.order_type == "MARKET"].itertuples()
        assert (closing.ts_event, closing.price) == (at(150), real)


def test_incubation_mode_a_flat_bar_jumps_through_several_grid_levels(tmp_path: Path) -> None:
    # Sonda `g3`. El hueco (cierres de 02:06 a 02:16) solo coge los últimos minutos de la barra
    # de las 02:15, y no hay velas de 5m: una plana en su cierre. En esos minutos el precio cae
    # 170, tres niveles de la rejilla: la plana salta de 10 005,71 a 9 836,42 y las tres compras
    # se llenan, cada una a su precio y una sola vez.
    one = walk(11, sd=1.5, pushes={range(126, 134): -21.0})
    r = incubation_run(grid_config(walk_catalog(tmp_path, one, range(125, 136), {"15m": None})))
    sane_grid_run(r)
    assert gap_metrics(r) == (11, 0, 1, 11)
    assert (one.close.iloc[124], one.close.iloc[134]) == (10_005.71, 9_836.42)
    jumped = r.fills[r.fills.ts_event == at(135)]
    assert list(jumped.order_type) == ["LIMIT"] * 3
    assert list(jumped.price) == [9_950.0, 9_900.0, 9_850.0]
    assert r.equity.set_index("ts").price[at(135)] == 9_836.42


def test_incubation_mode_at_the_ends_of_a_gap(tmp_path: Path) -> None:
    # Sonda `x` del revisor de Inc-4 (m-5): tres extremos que solo cubría la tabla de la regla.
    # Plano a 10 000 hasta la 01:00 y a 9 950 después; entre la 01:00 y la 01:15 baja a 9 900.
    quarters = {15 * k: flat(10_000.0 if k < 4 else 9_950.0) for k in range(12)}
    quarters[60] = (10_000.0, 10_000.0, 9_900.0, 9_950.0)
    fives = {m: flat(10_000.0 if m < 60 else 9_950.0) for m in range(0, 180, 5)} | {
        60: (10_000.0, 10_000.0, 9_960.0, 9_970.0),
        65: (9_970.0, 9_970.0, 9_900.0, 9_930.0),
        70: (9_930.0, 9_950.0, 9_930.0, 9_950.0),
    }
    minutes = {m: flat(10_000.0 if m < 60 else 9_950.0) for m in range(180)}
    plan = ("BUY 1.00000;BUY 0.50000 @ 9940", "", "", "", "SELL 0.50000")

    def gapped(
        name: str, missing: Sequence[int], orders: tuple[str, ...], five: bool
    ) -> runner.Result:
        ones = {m: candle for m, candle in minutes.items() if m not in missing}
        series = {"15m": quarters, "1m": ones} | ({"5m": fives} if five else {})
        return incubation_run(quarters_config(series_catalog(tmp_path / name, series, 4), orders))

    # El hueco acaba justo en un cierre (faltan de 01:01 a 01:15): las tres de 5m, sin plana y
    # sin nada por ejecutar. La límite, en la de 01:05 a 01:10, que baja a 9 900.
    r = gapped("exact", range(60, 75), plan, five=True)
    assert [(f.ts_event, f.price) for f in r.fills.itertuples()] == [
        (at(15), 10_000.0), (at(70), 9_940.0), (at(75), 9_950.0),
    ]  # fmt: skip
    assert gap_metrics(r) == (15, 15, 0, 0)
    # La última barra, sin sus tres últimos minutos y sin vela que quepa: una plana en el último
    # cierre, con su orden a mercado y su fila de la curva.
    r = gapped("last", range(177, 180), ("BUY 1.00000", *[""] * 10, "SELL 0.50000"), five=False)
    assert gap_metrics(r) == (3, 0, 1, 3)
    sold = r.fills.iloc[-1]
    assert (sold.ts_event, sold.price) == (at(180), 9_950.0)
    assert r.equity.ts.iloc[-1] == at(180)
    # Dos huecos con un solo minuto en medio (está el de la 01:08): no cabe la de 15m, ni la de
    # 5m de 01:05 a 01:10, que lo tiene dentro. Las de 01:05 y 01:15 sí: la límite se llena en
    # la segunda, que abre ya por debajo de ella.
    r = gapped("two", [m for m in range(60, 75) if m != 67], plan, five=True)
    assert [(f.ts_event, f.price) for f in r.fills.itertuples()] == [
        (at(15), 10_000.0), (at(75), 9_940.0), (at(75), 9_950.0),
    ]  # fmt: skip
    assert gap_metrics(r) == (14, 10, 0, 4)


def test_incubation_mode_liquidates_a_grid_inside_a_gap(tmp_path: Path) -> None:
    # Sonda `g4` del revisor de Inc-4. GridNeutral a 20x y con el stop lejos; dentro del hueco
    # el precio cae 600 en 20 minutos y los recupera en otros 20.
    one = walk(13, sd=2.0, pushes={range(140, 160): -30.0, range(160, 180): 30.0})

    def liquidated(name: str, gap: range, coarse: Sequence[str], incubation: bool) -> tuple:
        path = walk_catalog(tmp_path / name, one, gap, dict.fromkeys(coarse))
        cfg = grid_config(path, leverage=20, stop_k=50.0)
        r = incubation_run(cfg) if incubation else runner.run(cfg)
        liq = r.liquidation
        assert liq is not None and not liq["backstop"]
        return (
            pd.Timestamp(liq["ts"], tz="UTC"),
            round(liq["price"], 2),
            int((r.fills.order_type == "LIMIT").sum()),
            round(r.equity.equity.iloc[-1], 2),
        )

    # Con el 1m entero: a las 02:40, con seis compras llenas.
    truth = liquidated("whole", range(0), ("5m", "15m"), incubation=False)
    assert truth == (at(160), 9_453.39, 6, 6_516.90)
    # Con velas de 5m en el hueco, lo mismo: la de 02:35 a 02:40 lo ve.
    assert liquidated("fives", WALK_GAP, ("5m", "15m"), incubation=True) == truth
    # Con solo las de 15m liquida en la de 02:30 a 02:45, tras llenar la sexta compra, que el
    # precio cruzó antes de su precio de liquidación: lo mismo que el 1m, cinco
    # minutos después. Antes liquidaba la posición de su apertura (cinco compras, a 9 477,45) y
    # perdía un margen menos: 7 090,03, 573 mejor.
    assert liquidated("quarters", WALK_GAP, ("15m",), incubation=True) == (at(165), *truth[1:])


def test_incubation_mode_refuses_a_gap_with_a_candle_off_its_grid(tmp_path: Path) -> None:
    # Revisor de Inc-4, m-2. Que nunca haya dos velas sobre el mismo minuto descansa en que cada
    # una cierre en un múltiplo de su intervalo. Con una de 5m que cierra a la 01:07 entre las de
    # 01:05 y 01:10, la regla elegiría las tres, que se pisan: se niega, en `prepare`. El
    # catálogo de hoy no tiene ninguna así; es para la que llegue.
    plan = ("BUY 1.00000",)
    fives = {m: flat(9_950.0) for m in range(0, 180, 5)}
    askew = fives | {62: flat(9_950.0)}
    quarters = {15 * k: flat(9_950.0) for k in range(12)}
    with_gap = {m: flat(9_950.0) for m in range(180) if not 55 <= m < 80}
    path = series_catalog(tmp_path / "5m", {"15m": quarters, "5m": askew, "1m": with_gap}, 4)
    cfg = quarters_config(path, plan)
    with pytest.raises(ValueError, match="1 .*-5-MINUTE-.* bars do not close on a multiple"):
        runner.prepare(cfg, incubation=True)
    # Sin huecos no se lee la escalera: el modo no la mira, como el backtest de siempre.
    whole = {m: flat(9_950.0) for m in range(180)}
    path = series_catalog(tmp_path / "whole", {"15m": quarters, "5m": askew, "1m": whole}, 4)
    assert gap_metrics(incubation_run(quarters_config(path, plan))) == (0, 0, 0, 0)

    # Lo mismo con una de 1m torcida (cierra a la 01:07:30) y un hueco.
    path = series_catalog(tmp_path / "1m", {"15m": quarters, "5m": fives}, 4)
    opens = [at(m) for m in with_gap] + [at(66) + pd.Timedelta("30s")]
    candles = pd.DataFrame(9_950.0, index=pd.DatetimeIndex(sorted(opens)), columns=OHLC)
    bars = candles_to_bars(candles.assign(volume=1000.0), INST, INTERVALS["1m"])
    ParquetDataCatalog(path).write_data(bars)
    with pytest.raises(ValueError, match="1 .*-1-MINUTE-.* bars do not close on a multiple"):
        runner.prepare(quarters_config(path, plan), incubation=True)


def test_the_intervals_nest_from_the_finest_to_the_coarsest() -> None:
    # `runner.fill_gaps` cuenta con ello: las velas de dos intervalos o no se tocan o una
    # contiene a la otra, y por eso nunca hay dos sobre el mismo minuto. Un 3m, o un 8h junto a
    # un 12h, lo rompería.
    deltas = [i.delta.value for i in INTERVALS.values()]
    assert deltas == sorted(deltas)
    assert all(coarse % fine == 0 for fine, coarse in itertools.pairwise(deltas))


def minute_closes(minutes: Sequence[int]) -> np.ndarray:
    """Pasa a ns unos cierres en minutos."""
    return np.array([m * 60_000_000_000 for m in minutes], dtype="int64")


def cover(
    strategy: Sequence[int], missing: range, ladder: Mapping[int, Sequence[int]]
) -> tuple[list[tuple[int, int]], list[int], int]:
    """Aplica `runner.gap_cover` en minutos: (velas elegidas, cierres con plana, sin ejecutar).

    :param strategy: los cierres de las barras de la estrategia; hay barra de 1m en cada minuto
        desde el primero hasta el último salvo en `missing`.
    :param ladder: por duración, los cierres de las velas de ese intervalo que hay.
    :returns: las elegidas, como (duración, cierre).
    """
    have = [m for m in range(strategy[0], strategy[-1] + 1) if m not in missing]
    steps = [(d * 60_000_000_000, minute_closes(closes)) for d, closes in ladder.items()]
    c = runner.gap_cover(minute_closes(strategy), minute_closes(have), steps, 60_000_000_000)
    chosen = [(list(ladder)[step], list(ladder.values())[step][i]) for step, i in c.candles]
    return chosen, [strategy[i] for i in c.flat], c.unexecuted


def every(step: int, last: int, first: int = 0, without: Sequence[int] = ()) -> list[int]:
    """Los cierres cada `step` minutos en (first, last], sin los de `without`."""
    return [m for m in range(first + step, last + 1, step) if m not in without]


def test_the_rule_of_the_candles_that_execute_a_gap() -> None:
    # La regla de Inc-4, caso a caso (docs/backtest.md, "Incubación"), en minutos desde T0. La
    # estrategia, de 15m, de 00:15 a 03:00; sus velas, sin la primera, son el último escalón.
    quarters = every(15, 180)
    fives, own = every(5, 180), quarters[1:]
    # Un hueco de 20 minutos desde las :03 (faltan 01:04 a 01:23): las tres de 5m que caben
    # enteras. La de 01:05 y la de 01:25 tienen 1m dentro; sus minutos del hueco, sin ejecutar.
    assert cover(quarters, range(64, 84), {5: fives, 15: own}) == (
        [(5, 70), (5, 75), (5, 80)], [], 5,
    )  # fmt: skip
    # El mismo sin 5m: ninguna cabe (la de 15m de 01:15 tiene 1m dentro). Plana a las 01:15.
    assert cover(quarters, range(64, 84), {5: [], 15: own}) == ([], [75], 20)
    # Faltan 01:01 a 01:15, la 5m de 01:10 no está y la 15m sí: la 15m sustituye a las dos de
    # 5m, y no queda nada sin ejecutar.
    fives_but_one = every(5, 180, without=[70])
    assert cover(quarters, range(61, 76), {5: fives_but_one, 15: own}) == ([(15, 75)], [], 0)
    # Sin la 15m tampoco (no hay barra de la estrategia a las 01:15: ni plana): las dos de 5m.
    holed = [m for m in quarters if m != 75]
    assert cover(holed, range(61, 76), {5: fives_but_one, 15: holed[1:]}) == (
        [(5, 65), (5, 75)], [], 5,
    )  # fmt: skip
    # Toca el principio (faltan 00:15 a 00:40): plana en el primer cierre, que ninguna vela
    # puede cubrir (su interior es de antes), y las de después.
    assert cover(quarters, range(15, 41), {5: fives, 15: own}) == (
        [(5, m) for m in (20, 25, 30, 35, 40)], [15], 0,
    )  # fmt: skip
    assert cover(quarters, range(15, 41), {5: [], 15: own}) == ([(15, 30)], [15], 10)
    # Toca el final (faltan 02:38 a 03:00).
    assert cover(quarters, range(158, 181), {5: fives, 15: own}) == (
        [(5, m) for m in (165, 170, 175, 180)], [], 3,
    )  # fmt: skip
    assert cover(quarters, range(158, 181), {5: [], 15: own}) == ([(15, 180)], [165], 8)
    # Falta solo el minuto de un cierre: una plana.
    assert cover(quarters, range(75, 76), {5: fives, 15: own}) == ([], [75], 1)
    # Sin ninguna vela de 01:01 a 01:45, ni las de la estrategia: nada.
    holed = [m for m in quarters if m not in (75, 90, 105)]
    left = every(5, 180, without=range(61, 106))
    assert cover(holed, range(61, 106), {5: left, 15: holed[1:]}) == ([], [], 45)
    # Sin ningún 1m: cada vela de la estrategia tras la primera, y la plana del primer cierre.
    assert cover(quarters, range(15, 181), {15: own}) == ([(15, m) for m in own], [15], 0)
    # Sin huecos, nada.
    assert cover(quarters, range(0), {5: fives, 15: own}) == ([], [], 0)
    # Con los cierres en uint64, como los da pyarrow, lo mismo (revisor de Inc-4, m-6: los
    # restaba sin signo, y fallaba).
    minute = 60_000_000_000
    have = minute_closes([m for m in range(15, 181) if m not in range(64, 84)])
    signed = [minute_closes(quarters), have, minute_closes(fives)]
    unsigned = [a.astype("uint64") for a in signed]
    for strategy, execution, five in (signed, unsigned):
        c = runner.gap_cover(strategy, execution, [(5 * minute, five)], minute)
        assert ([fives[i] for _, i in c.candles], c.flat, c.unexecuted) == ([70, 75, 80], [], 5)

    # Estrategia de 4h (de 04:00 a 12:00) con un hueco de 06:08 a 07:26 dentro de su vela: 15 de
    # 5m, y 4 minutos de los bordes sin ejecutar. Las de 15m, 30m y 1h que caben no entran (las
    # de 5m ya las cubren), y la de 4h no cabe.
    four = every(240, 720)
    steps = {d: every(d, 720) for d in (5, 15, 30, 60)} | {240: four[1:]}
    chosen, flats, unexecuted = cover(four, range(368, 447), steps)
    assert chosen == [(5, m) for m in range(375, 446, 5)] and (flats, unexecuted) == ([], 4)
    # Sin 5m (un hueco viejo): cuatro de 15m, y 19 minutos sin ejecutar.
    chosen, flats, unexecuted = cover(four, range(368, 447), steps | {5: []})
    assert chosen == [(15, m) for m in (390, 405, 420, 435)] and (flats, unexecuted) == ([], 19)
    # Media hora (06:01 a 06:30) con las 5m salvo una: la 15m de ese cuarto y las 5m del otro.
    steps = steps | {5: every(5, 720, without=[370])}
    assert cover(four, range(361, 391), steps) == (
        [(15, 375), (5, 380), (5, 385), (5, 390)], [], 0,
    )  # fmt: skip
    # Y sin esa 15m: sube a la de 30m, que lo sustituye todo.
    steps = steps | {15: every(15, 720, without=[375])}
    assert cover(four, range(361, 391), steps) == ([(30, 390)], [], 0)


def test_a_strategy_bar_without_its_closing_minute_fills_at_the_minute_before(
    tmp_path: Path,
) -> None:
    # Revisor del paso 2 de la incubación, m-6: lo mismo que en un hueco de la incubación, en
    # pequeño y en el backtest de siempre. Falta solo la vela de 1m que cierra a la 01:15 (1 de
    # 165 minutos, por debajo del 1 % de `max_unwatched_share`), y en ella el precio baja de
    # 10 000 a 9 950. La orden a mercado de esa barra se llena al último cierre de 1m, el de la
    # 01:14 (10 000), y la curva se valora ahí. Esto fija lo que hace hoy, sin decidirlo (Inc-4).
    # Su incidencia hoy es cero (docs/backtest.md, "Barras de ejecución").
    quarters = [flat(10_000.0)] * 4 + [(10_000.0, 10_000.0, 9_950.0, 9_950.0)] + [flat(9_950.0)] * 7
    minutes = {m: flat(10_000.0 if m < 74 else 9_950.0) for m in range(180) if m != 74}
    path = quarters_catalog(tmp_path, quarters, minutes, funding_rate=0.001)
    r = runner.run(quarters_config(path, ("BUY 1.00000", "", "", "", "SELL 0.50000")))
    assert r.extra_metrics["unwatched_minutes"] == 1
    opened, sold = r.fills.itertuples()
    assert (sold.ts_event, sold.price) == (T0 + pd.Timedelta("1h15min"), 10_000.0)
    assert r.equity.set_index("ts").price[T0 + pd.Timedelta("1h15min")] == 10_000.0
    # En el cierre siguiente, con su 1m, la curva ya ve el precio real.
    assert r.equity.set_index("ts").price[T0 + pd.Timedelta("1h30min")] == 9_950.0


def test_slippage_on_every_market_fill(tmp_path: Path) -> None:
    # Sube y luego baja: el cruce entra largo, da la vuelta a corto (dos órdenes en un instante)
    # y la estrategia cierra al final. Cada fill paga 1,5 pb de su nocional.
    closes = [100.0 * (1 + k / 100) for k in range(8)] + [107.0 - 2 * k for k in range(1, 8)]
    cfg = run_config(make_catalog(tmp_path, closes), leverage=1, exposure=1, slippage_bps=1.5)
    sma = config.Strategy("cayiforge.strategies.sma_cross:SmaCross", {"fast": 2, "slow": 3})
    r = runner.run(dataclasses.replace(cfg, strategy=sma))
    m = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 1, r.liquidation)

    assert len(r.fills) >= 3 and len(r.trades) >= 2
    assert r.fills.slippage.to_numpy() == pytest.approx(
        (r.fills.quantity * r.fills.price * 1.5e-4).to_numpy()
    )
    assert r.trades.slippage.sum() == pytest.approx(r.fills.slippage.sum())
    assert m["slippage_paid"] == pytest.approx(r.fills.slippage.sum())
    assert r.trades.closed.all()
    assert r.trades.net_pnl.sum() == pytest.approx(m["net_pnl"])  # el slippage está en la equity
    assert m["trading_pnl"] - m["commissions"] - m["slippage_paid"] + m["funding"] == (
        pytest.approx(m["net_pnl"])
    )


def test_binance_funding_stands_in_before_hyperliquids(tmp_path: Path) -> None:
    # Hyperliquid empieza en la hora 16 (+48 ms); Binance paga a las 0, 8 y 16 h (+20 ms).
    path = make_catalog(tmp_path, [10_000.0] * 24, 0.0001, funding_from=15)
    binance_rate = 0.0002
    ParquetDataCatalog(path).write_data(
        [
            FundingRateUpdate(
                instrument_id=INST.id, rate=Decimal(str(binance_rate)), interval=480, ts_event=ts,
                ts_init=ts,
            )
            for ts in (pd.date_range(T0, periods=3, freq="8h") + pd.Timedelta("20ms"))
            .as_unit("ns")
            .asi8
        ]
    )  # fmt: skip
    cfg = run_config(path, leverage=1, exposure=1)
    r = runner.run(cfg)

    # La hora 0 es anterior a la primera barra, y la 16 es de Hyperliquid: no se paga dos veces.
    (proxy,) = r.funding[r.funding.proxy].itertuples()
    assert proxy.ts == T0 + pd.Timedelta("8h20ms")
    assert proxy.rate == pytest.approx(binance_rate * 1.93)
    assert len(r.funding[~r.funding.proxy]) == 8  # pagados tras los cierres de las 16 h ... 23 h
    m = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 1, r.liquidation)
    assert m["funding_proxy_share"] == pytest.approx(8 / (8 + 8))  # 8 h de proxy, 8 h de HL

    # El modelo afín: intercepto por hora por las 8 h que cubre el pago, más la pendiente.
    affine = dataclasses.replace(
        cfg.venue, funding_proxy_factor=1.5, funding_proxy_intercept=0.000004
    )
    r = runner.run(dataclasses.replace(cfg, venue=affine))
    (proxy,) = r.funding[r.funding.proxy].itertuples()
    assert proxy.rate == pytest.approx(0.000004 * 8 + 1.5 * binance_rate)


@pytest.mark.parametrize(
    "low, price, equity",
    [
        (9_100.0, LIQ_PX, 10 * LIQ_PX * (0.0125 - FEE)),  # la liquidación a mercado deja el resto
        (9_000.0, BACKSTOP_PX, 0.0),  # más allá del backstop: se pierde todo
    ],
)
def test_liquidation_stops_the_run(tmp_path: Path, low: float, price: float, equity: float) -> None:
    closes = [10_000.0, 9_500.0, 9_200.0, low, 9_500.0, 9_000.0]
    cfg = run_config(make_catalog(tmp_path, closes), leverage=11, exposure=exact(10))
    r = runner.run(cfg)

    liq = r.liquidation
    assert liq["ts"] == (T0 + pd.Timedelta(hours=4)).value  # cierre de la barra que bajó a `low`
    first = r.equity.iloc[0]  # recién comprados a 10 000: la liquidación, a 9 118.48 (−8.8 %)
    assert first.liq_price == pytest.approx(LIQ_PX)
    assert first.liq_distance == pytest.approx((10_000 - LIQ_PX) / 10_000)
    assert liq["backstop"] == (equity == 0.0)
    assert liq["price"] == pytest.approx(price)
    assert liq["equity"] == pytest.approx(equity, abs=1e-6)
    assert r.equity.ts.iloc[-1] == pd.Timestamp(liq["ts"], tz="UTC")  # nada después
    assert r.equity.equity.iloc[-1] == pytest.approx(equity, abs=1e-6)
    (trade,) = r.trades.itertuples()
    assert trade.liquidated and trade.exit_px == pytest.approx(price)
    assert trade.net_pnl == pytest.approx(equity - 10_000)
    assert trade.mae == pytest.approx(10 * (price - 10_000))  # no más allá de la liquidación
    assert r.fills.order_type.iloc[-1] == "LIQUIDATION"


def test_the_worst_price_of_a_bar_counts_for_the_liquidation_distance(tmp_path: Path) -> None:
    # 10 BTC comprados a 10 000 con 10 000 en cross (liquidación a 9 118,48; a 11x, que a 10x
    # no caben con el colchón de envío). La 2.ª barra baja a 9 130, a un 0,13 % de liquidar, y
    # cierra en 9 990: al cierre la distancia nunca baja del 8,7 %.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 9_130, 9_990),
            (9_990, 10_000, 9_990, 10_000)]  # fmt: skip
    r = runner.run(run_config(ohlc_catalog(tmp_path, rows), leverage=11, exposure=exact(10)))
    m = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 11, r.liquidation)
    near = (9_130 - LIQ_PX) / 9_130
    assert r.liquidation is None
    assert r.equity.liq_distance.min() > 0.087  # la de cierre no lo ve
    assert m["liquidation_distance_worst"] == pytest.approx(near)
    assert list(r.equity.liq_distance_worst) == pytest.approx(
        [(10_000 - LIQ_PX) / 10_000, near, (9_990 - LIQ_PX) / 9_990]
    )
    (trade,) = r.trades.itertuples()
    assert trade.liq_distance_worst == pytest.approx(near)
    assert (trade.mae, trade.mfe) == pytest.approx((10 * (9_130 - 10_000), 0.0))
    assert trade.mae_return == pytest.approx(-8_700 / 10_000)


def test_in_isolated_the_distance_uses_the_isolated_margin(tmp_path: Path) -> None:
    # 3 BTC a 10x: en isolated respaldan 3 000 menos la comisión y la liquidación cae, como con
    # 10 BTC en cross, en 9 118,48; en cross respaldaría toda la cuenta (hasta ~6 755).
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 9_130, 9_990)]
    cfg = run_config(ohlc_catalog(tmp_path, rows), leverage=10, exposure=3)
    isolated = dataclasses.replace(cfg.account, margin_mode="isolated")
    r = runner.run(dataclasses.replace(cfg, account=isolated))
    assert r.trades.liq_distance_worst.iloc[0] == pytest.approx((9_130 - LIQ_PX) / 9_130)


def test_a_liquidation_shows_as_a_negative_distance(tmp_path: Path) -> None:
    closes = [10_000.0, 9_500.0, 9_200.0, 9_100.0, 9_500.0]
    r = runner.run(run_config(make_catalog(tmp_path, closes), leverage=11, exposure=exact(10)))
    m = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 11, r.liquidation)
    assert m["liquidation_distance_worst"] == pytest.approx((9_100 - LIQ_PX) / 9_100)
    assert r.trades.liq_distance_worst.iloc[0] < 0


def test_mae_and_mfe_follow_the_whole_position_as_it_averages(tmp_path: Path) -> None:
    # Compra 1 a 10 000; la barra siguiente sube a 10 100 y baja a 9 500, y compra otra a 9 600
    # (media 9 800); la siguiente sube a 9 900 y baja a 9 400, y lo vende todo a 9 850.
    # MAE: 1 × (9 500 − 10 000) = −500 y luego 2 × (9 400 − 9 800) = −800: la segunda.
    # MFE: 1 × (10 100 − 10 000) = +100 y luego 2 × (9 900 − 9 800) = +200.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_100, 9_500, 9_600),
            (9_600, 9_900, 9_400, 9_850), (9_850, 9_850, 9_850, 9_850)]  # fmt: skip
    cfg = run_config(ohlc_catalog(tmp_path, rows), leverage=3, exposure=1)  # 2 BTC con 10 000
    plan = ("BUY 1.00000", "BUY 1.00000", "SELL 2.00000")
    r = runner.run(
        dataclasses.replace(cfg, strategy=config.Strategy(f"{__name__}:Orders", {"orders": plan}))
    )
    (trade,) = r.trades.itertuples()
    assert trade.closed and trade.entry_px == pytest.approx(9_800)
    assert (trade.mae, trade.mfe) == pytest.approx((-800.0, 200.0))
    assert (trade.mae_return, trade.mfe_return) == pytest.approx((-0.08, 0.02))
    balance = 10_000 - (10_000 + 9_600) * FEE
    liq = (2 * 9_800 - balance) / (2 * (1 - 0.0125))
    assert trade.liq_distance_worst == pytest.approx((9_400 - liq) / 9_400)


def test_the_mfe_after_a_fill_inside_the_bar_counts_only_what_was_seen(tmp_path: Path) -> None:
    # Una compra a 9 900 se llena dentro de una barra que también subió a 10 200: quizá antes del
    # fill, así que de esa barra solo cuentan el fill y el cierre (9 950: +50). El mínimo, 9 800,
    # sí cuenta para la MAE (−100). La barra siguiente, ya con la posición, sube a 9 960: +60.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_200, 9_800, 9_950),
            (9_950, 9_960, 9_900, 9_940)]  # fmt: skip
    (trade,) = limit_run(ohlc_catalog(tmp_path, rows), price=9_900.0).trades.itertuples()
    assert (trade.mae, trade.mfe) == pytest.approx((-100.0, 60.0))


def test_the_mfe_before_a_fill_inside_the_bar_counts_only_the_open(tmp_path: Path) -> None:
    # Largo de 1 a 10 000; dentro de la barra siguiente, que va de 9 800 a 10 200, se llena otra
    # compra a 9 900 (media 9 950). El máximo pudo ser después del fill: la posición de 1 solo vio
    # seguro la apertura (0) y el fill (−100), y la de 2, el fill y el cierre (2 × (9 950 −
    # 9 950) = 0). La MAE, en cambio, toma las dos al mínimo: 1 × −200 y 2 × −150 = −300.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_200, 9_800, 9_950)]
    r = limit_run(ohlc_catalog(tmp_path, rows), leverage=3, price=9_900.0, market_first="1.00000")
    (trade,) = r.trades.itertuples()
    assert (trade.mae, trade.mfe) == pytest.approx((-300.0, 0.0))


def test_the_mfe_of_a_short_after_a_fill_inside_the_bar(tmp_path: Path) -> None:
    # Un corto vendido a 10 100 dentro de una barra que cierra en 9 900: vio seguro el fill y el
    # cierre, +200. La barra siguiente (9 950) no pasa de +150.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_200, 9_800, 9_900),
            (9_950, 9_950, 9_950, 9_950)]  # fmt: skip
    r = limit_run(ohlc_catalog(tmp_path, rows), leverage=2, price=10_100.0, side="SELL")
    assert list(r.trades.mfe) == pytest.approx([200.0])


@pytest.mark.parametrize(
    "plan, mfe",
    [
        (("BUY 1.00000;SELL 1.00000 @ 10150", "", ""), 150.0),  # lo cierra entero a 10 150
        (("BUY 2.00000;SELL 1.00000 @ 10150", "", "SELL 1.00000"), 300.0),  # la mitad
    ],
)
def test_a_limit_that_takes_profit_counts_its_fill_for_the_mfe(
    tmp_path: Path, plan: tuple[str, ...], mfe: float
) -> None:
    # El máximo de la barra (10 200) pudo llegar después del fill, pero el precio del fill lo
    # vio seguro la posición entera que había antes de él.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_200, 9_950, 10_050),
            (10_050, 10_050, 10_050, 10_050)]  # fmt: skip
    t = orders_run(ohlc_catalog(tmp_path, rows), plan, leverage=3).trades
    assert list(t.mfe) == pytest.approx([mfe])
    assert (t.mfe >= t.realized_pnl + t.commissions).all()  # al menos lo que ganó por precio


@pytest.mark.parametrize("margin_mode, leverage", [("cross", 2), ("isolated", 2)])
def test_a_position_that_lives_inside_one_bar_has_its_excursions(
    tmp_path: Path, margin_mode: str, leverage: float
) -> None:
    # Dos límites dentro de la misma barra: vende a 10 100 (de camino al máximo, 10 200) y
    # recompra a 9 900. El corto pudo ver el máximo: MAE −100; y vio seguro su cierre: MFE +200.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_200, 9_800, 10_000),
            (10_000, 10_000, 10_000, 10_000)]  # fmt: skip
    plan = ("SELL 1.00000 @ 10100;BUY 1.00000 @ 9900", "", "")
    r = orders_run(ohlc_catalog(tmp_path, rows), plan, leverage, margin_mode)
    (trade,) = r.trades.itertuples()
    assert (trade.mae, trade.mfe) == pytest.approx((-100.0, 200.0))
    # Lo que respalda el corto: en cross, la cuenta; en isolated, su margen inicial. Menos la
    # comisión maker de la venta en los dos casos.
    collateral = (10_000 if margin_mode == "cross" else 10_100 / leverage) - 10_100 * 0.00015
    liq = (-10_100 - collateral) / (-(1 + 0.0125))
    assert trade.liq_distance_worst == pytest.approx(-(10_200 - liq) / 10_200)


def test_orders_filled_at_the_close_are_not_checked_against_their_bar(tmp_path: Path) -> None:
    # Una compra límite a 9 900 se llena en una barra que baja a 9 500, y al cierre la estrategia
    # vende 2 a mercado. El largo es lo que se comprueba contra la barra (a 40x en isolated
    # cae más allá del backstop y se liquida), no el corto que habría abierto el cierre.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_200, 9_500, 9_950),
            (9_950, 9_950, 9_950, 9_950)]  # fmt: skip
    plan = ("BUY 1.00000 @ 9900", "SELL 2.00000", "")
    r = orders_run(ohlc_catalog(tmp_path, rows), plan, 40, "isolated")
    margin = 9_900 / 40 - 9_900 * 0.00015
    price = (9_900 - margin) / (1 - 0.0125 * 2 / 3)
    liq = r.liquidation
    assert liq is not None
    assert liq["after_fills"] and liq["backstop"] and liq["position"] == 1
    assert liq["price"] == pytest.approx(price)
    assert list(r.fills.order_type) == ["LIMIT", "LIQUIDATION"]  # la venta no llegó a llenarse
    (trade,) = r.trades.itertuples()
    assert trade.liquidated and trade.side == "long"
    assert trade.mae == pytest.approx(price - 9_900)  # hasta la liquidación, no hasta 9 500


def test_a_position_opened_at_the_close_starts_its_excursions_there(tmp_path: Path) -> None:
    # Lo mismo en cross y sin apalancar: el largo se cierra y el corto abre al cierre (9 950).
    # El corto no vio nada de esa barra: su MFE no sale del mínimo ni del fill del largo.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 9_500, 9_950),
            (9_950, 10_400, 9_950, 10_000)]  # fmt: skip
    plan = ("BUY 1.00000 @ 9900", "SELL 2.00000", "")
    long, short = orders_run(ohlc_catalog(tmp_path, rows), plan).trades.itertuples()
    assert (long.mae, long.mfe) == pytest.approx((-400.0, 50.0))
    assert (short.mae, short.mfe) == pytest.approx((-450.0, 0.0))


def test_mae_and_mfe_of_a_short_that_averages(tmp_path: Path) -> None:
    # Un largo que gana 100 deja la equity en 10 100 menos comisiones; luego un corto de 1 a
    # 10 100 que promedia con otro a 10 500 (media 10 300). MAE: −500 y luego 2 × −400 = −800.
    # MFE: +100 y luego 2 × +200 = +400. Sobre la equity al abrir el corto, no sobre el capital.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_100, 10_000, 10_100),
            (10_100, 10_100, 10_100, 10_100), (10_100, 10_600, 10_000, 10_500),
            (10_500, 10_700, 10_100, 10_200), (10_200, 10_200, 10_200, 10_200)]  # fmt: skip
    plan = ("BUY 1.00000", "SELL 1.00000", "SELL 1.00000", "SELL 1.00000", "BUY 2.00000")
    _, short = orders_run(ohlc_catalog(tmp_path, rows), plan, leverage=3).trades.itertuples()
    assert short.side == "short" and short.entry_px == pytest.approx(10_300)
    assert (short.mae, short.mfe) == pytest.approx((-800.0, 400.0))
    equity = 10_000 + 100 - (10_000 + 10_100) * FEE
    assert short.equity_at_open == pytest.approx(equity)
    assert (short.mae_return, short.mfe_return) == pytest.approx((-800 / equity, 400 / equity))


def test_cycles_and_trades_that_do_not_match_fail() -> None:
    with pytest.raises(RuntimeError, match="position cycles"):
        runner.cycles_per_trade([], pd.Series([T0]))


def test_market_liquidation_pays_slippage(tmp_path: Path) -> None:
    closes = [10_000.0, 9_500.0, 9_200.0, 9_100.0, 9_500.0]
    cfg = run_config(
        make_catalog(tmp_path, closes), leverage=11, exposure=exact(10), slippage_bps=1.5
    )
    r = runner.run(cfg)
    balance = BALANCE - 10 * 10_000 * 1.5e-4  # la entrada también deslizó
    p = (100_000 - balance) / (10 * (1 - 0.0125))
    assert r.liquidation["price"] == pytest.approx(p)
    assert r.liquidation["equity"] == pytest.approx(10 * p * (0.0125 - FEE - 1.5e-4))
    (trade,) = r.trades.itertuples()
    assert trade.slippage == pytest.approx(10 * 10_000 * 1.5e-4 + 10 * p * 1.5e-4)
    assert trade.net_pnl == pytest.approx(r.liquidation["equity"] - 10_000)


@pytest.mark.parametrize(
    "low, backstop",
    [(9_100.0, False), (9_000.0, True)],
)
def test_isolated_liquidation_risks_only_the_isolated_margin(
    tmp_path: Path, low: float, backstop: bool
) -> None:
    # 3 BTC a 10 000 con apalancamiento 10: margen aislado de 3 000 menos la comisión de 13,5.
    # En cross respalda todo el balance de 9 986,5 hasta ~6 755; en isolated cae a 9 118,48.
    path = make_catalog(tmp_path, [10_000.0, 9_500.0, 9_200.0, low, 9_500.0])
    cfg = run_config(path, leverage=10, exposure=exact(3))
    assert runner.run(cfg).liquidation is None  # en cross sobrevive

    isolated = dataclasses.replace(cfg.account, margin_mode="isolated")
    r = runner.run(dataclasses.replace(cfg, account=isolated))
    margin = 3_000 - 3 * 10_000 * FEE
    rest = 10_000 - 3 * 10_000 * FEE - margin  # 7 000: el resto del balance, intacto
    p = (3 * 10_000 - margin) / (3 * (1 - 0.0125))
    liq = r.liquidation
    assert liq["backstop"] == backstop
    if backstop:  # se pierde el margen aislado, nada más
        assert liq["equity"] == pytest.approx(rest)
    else:
        assert liq["price"] == pytest.approx(p)
        assert liq["equity"] == pytest.approx(rest + 3 * p * (0.0125 - FEE))
    (trade,) = r.trades.itertuples()
    assert trade.net_pnl == pytest.approx(liq["equity"] - 10_000)


class OrdersConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType
    # Lo de cada barra, separado por ";": "BUY 3.00000" a mercado, "SELL 1.00000 @ 10150" límite
    # post-only, o "" (nada). "RO" tras el lado la hace reduce-only ("SELLRO 1.00000 @ 10150"),
    # y unos minutos tras el precio, GTD: caduca a esos minutos de T0 ("SELL 1.00000 @ 10150 70").
    # Un *time in force* tras el precio la envía con él y sin post-only ("BUY 1.00000 @ 10150 IOC").
    orders: tuple[str, ...]


class Orders(Strategy):
    """Envía las órdenes previstas para cada barra."""

    def on_start(self) -> None:
        self.subscribe_bars(self.config.bar_type)
        self.n = 0

    def on_bar(self, bar: Bar) -> None:
        planned = self.config.orders[self.n] if self.n < len(self.config.orders) else ""
        for action in filter(None, planned.split(";")):
            name, qty, *limit = action.split()
            reduce_only = name.endswith("RO")
            side = OrderSide[name.removesuffix("RO")]
            iid, qty = self.config.instrument_id, Quantity.from_str(qty)
            if limit:
                price = Price(float(limit[1]), bar.close.precision)
                last = limit[2] if len(limit) > 2 else ""
                expire = at(int(last)).to_pydatetime() if last.isdigit() else None
                tif = TimeInForce[last] if last.isalpha() else TimeInForce.GTC
                order = self.order_factory.limit(
                    iid,
                    side,
                    qty,
                    price,
                    post_only=not last.isalpha(),
                    reduce_only=reduce_only,
                    time_in_force=TimeInForce.GTD if expire else tif,
                    expire_time=expire,
                )
            else:
                order = self.order_factory.market(iid, side, qty, reduce_only=reduce_only)
            self.submit_order(order)
        self.n += 1


def without_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Apaga el fallo de un run cuyas límites reduce-only suman más que la posición.

    Para los tests que fijan qué les pasa dentro de una vela, escritos antes que ese fallo: un run
    así ya no acaba (`test_reduce_only_limits_that_add_up_to_more_than_the_position_fail_the_run`).
    """
    monkeypatch.setattr(venue.HyperliquidModule, "over_the_cap", lambda module, ts_now: None)


def orders_run(
    path: str, plan: tuple[str, ...], leverage: float = 1, margin_mode: str = "cross"
) -> runner.Result:
    """Ejecuta Orders con `plan` sobre un catálogo."""
    cfg = run_config(path, leverage, 1)
    return runner.run(
        dataclasses.replace(
            cfg,
            account=dataclasses.replace(cfg.account, margin_mode=margin_mode),
            strategy=config.Strategy(f"{__name__}:Orders", {"orders": plan}),
        )
    )


def test_a_tracking_mismatch_with_nautilus_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    track = venue.HyperliquidModule.track_isolated
    monkeypatch.setattr(  # el módulo cuenta mal los fills: el doble
        venue.HyperliquidModule, "track_isolated", lambda m, q, *rest: track(m, 2 * q, *rest)
    )
    with pytest.raises(RuntimeError, match="isolated margin would not be reliable"):
        runner.run(run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1))


def test_isolated_margin_follows_the_fills(tmp_path: Path) -> None:
    path = make_catalog(tmp_path, [10_000.0, 9_800.0, 10_200.0, 10_000.0])
    cfg = run_config(path, leverage=4, exposure=1)  # a 3x, 3 BTC a 10 050 ya no caben
    plan = ("BUY 3.00000", "SELL 1.00000", "SELL 1.00000", "BUY 1.00000")
    cfg = dataclasses.replace(
        cfg,
        account=dataclasses.replace(cfg.account, margin_mode="isolated"),
        strategy=config.Strategy(f"{__name__}:Orders", {"orders": plan}),
    )
    margins = list(runner.run(cfg).equity.isolated_margin)
    m1 = 30_000 / 4 - 30_000 * FEE  # el margen inicial de la apertura, menos su comisión
    m2 = (m1 - 9_800 * FEE) * 2 / 3  # la comisión se reparte, y se libera un tercio; sin la pérdida
    m3 = (m2 - 10_200 * FEE) / 2  # tampoco entra la ganancia
    m4 = m3 + 10_000 / 4 - 10_000 * FEE  # una entrada nueva aporta su propio margen
    assert margins == pytest.approx([m1, m2, m3, m4])


@pytest.mark.parametrize("rate", [0.001, -0.001], ids=["longs-pay", "shorts-pay"])
@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_the_funding_enters_the_isolated_margin_both_ways(
    tmp_path: Path, side: str, rate: float
) -> None:
    # 1 BTC a 10 000 a 10x, con el precio quieto: cada hora, 10 USD de funding, pagados o cobrados,
    # van al margen aislado de la posición, y su liquidación se acerca o se aleja con ellos. Hasta
    # el 2026-12-27 lo cobrado se quedaba fuera, en el saldo.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 5, rate), leverage=10, exposure=1)
    cfg = dataclasses.replace(
        cfg,
        account=dataclasses.replace(cfg.account, margin_mode="isolated"),
        strategy=config.Strategy(f"{__name__}:Orders", {"orders": (f"{side} 1.00000",)}),
    )
    r = runner.run(cfg)
    q = 1 if side == "BUY" else -1
    hourly = -q * 10_000 * rate
    assert list(r.funding.payment) == pytest.approx([hourly] * 4)
    margins = [1_000 - 10_000 * FEE + n * hourly for n in range(5)]
    assert list(r.equity.isolated_margin) == pytest.approx(margins)
    prices = [(q * 10_000 - own) / (q * (1 - q * 0.0125)) for own in margins]
    assert list(r.equity.liq_price) == pytest.approx(prices)
    assert (abs(prices[-1] - 10_000) > abs(prices[0] - 10_000)) == (hourly > 0)
    assert list(r.equity.balance - r.equity.isolated_margin) == pytest.approx([9_000.0] * 5)


@pytest.mark.parametrize("mode", ["isolated", "cross"])
def test_a_run_says_how_many_fills_turned_an_isolated_position(tmp_path: Path, mode: str) -> None:
    # Cómo reparte Hyperliquid el margen en un solo fill que da la vuelta está sin medir. Aquí, dos
    # (la última orden cierra y ya). No cuentan en cross, donde ese margen no respalda nada, ni si
    # se cierra con una orden y se abre con otra: el run no trae ni la métrica ni el aviso.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 5), leverage=10, exposure=1)
    account = dataclasses.replace(cfg.account, margin_mode=mode)

    def turned(*orders: str) -> tuple[int | None, list[str]]:
        plan = config.Strategy(f"{__name__}:Orders", {"orders": orders})
        r = runner.run(dataclasses.replace(cfg, account=account, strategy=plan))
        texts = [w["text"] for w in r.warnings if w["code"] == "isolated_turns"]
        return r.extra_metrics.get("isolated_turns"), texts

    count, texts = turned("BUY 1.00000", "SELL 1.50000", "BUY 1.50000", "SELL 1.00000")
    assert (count, len(texts)) == ((2, 1) if mode == "isolated" else (None, 0))
    if texts:
        assert texts[0].startswith("2 fills closed an isolated position and opened the opposite")
    assert turned("BUY 1.00000", "SELL 1.00000", "SELL 0.50000") == (None, [])


def test_a_turn_says_what_the_other_rule_would_move_and_apart_when_it_ran_out_of_balance(
    tmp_path: Path,
) -> None:
    # Principal, 2026-12-27. A 10x con 10 000, 1 BTC a 10 000 y una venta de 1,5: el corto de 0,5
    # nace con 500, y la comisión de lo que abre son 2,25: un 0,45 % menos de margen, y la
    # liquidación (10 864,20) 4,50 / 1,0125 = 4,44 USD más cerca, 4,44 pb.
    cfg = run_config(make_catalog(tmp_path / "flat", [10_000.0] * 5), leverage=10, exposure=1)
    account = dataclasses.replace(cfg.account, margin_mode="isolated")

    def turned(
        path: str, *orders: str, leverage: float = 10
    ) -> tuple[runner.Result, dict[str, str]]:
        plan = config.Strategy(f"{__name__}:Orders", {"orders": orders})
        data = dataclasses.replace(cfg.data, catalog=path)
        levered = dataclasses.replace(account, leverage=leverage)
        r = runner.run(dataclasses.replace(cfg, account=levered, data=data, strategy=plan))
        return r, {w["code"]: w["text"] for w in r.warnings if "turns" in w["code"]}

    names = list(margin.Turns(count=1).metrics())
    # Sin vueltas, nada. Lo que va en su línea del registro, en test_freeze.py.
    r, said = turned(cfg.data.catalog, "BUY 1.00000", "SELL 1.00000")
    assert not said and not set(names) & set(r.extra_metrics)
    # Con una y saldo de sobra, la cifra normal.
    r, said = turned(cfg.data.catalog, "BUY 1.00000", "SELL 1.50000")
    figures = [r.extra_metrics[k] for k in names]
    assert figures == [1, pytest.approx(2.25 / 500), pytest.approx(4.5 / 1.0125), 0]
    assert list(said) == ["isolated_turns"]
    assert "0.45% less margin and a liquidation price 4.4 bps closer" in said["isolated_turns"]
    assert "an estimate, not the result under that rule" in said["isolated_turns"]
    # Con otra que no cabe y se rechaza (comprar 11 con un corto de 0,5), además la línea de más.
    r, said = turned(cfg.data.catalog, "BUY 1.00000", "SELL 1.50000", "BUY 11.00000")
    assert r.extra_metrics["orders_margin_rejected"] == 1
    assert list(said) == ["isolated_turns", "isolated_turns_short"]
    assert "1 turn was rejected or trimmed for margin" in said["isolated_turns_short"]
    assert "4.4 bps closer, but with a liquidation" in said["isolated_turns_short"]
    # La que entra, y lo libre no llega ni a la comisión de lo que abre: 30 BTC a 40x y vender 68.
    r, said = turned(cfg.data.catalog, "BUY 30.00000", "SELL 68.00000", leverage=40)
    free = r.equity.balance.iloc[1] - r.equity.isolated_margin.iloc[1]
    assert r.extra_metrics["orders_margin_rejected"] == 0 and 0 <= free < 38 * 10_000 * FEE
    assert "left no free balance" in said["isolated_turns_short"]
    # La límite que cabía al enviarla y al llenarse no, por los 1,50 por BTC de su comisión: de los
    # 9,99 que abría entran 9,97. Se cuenta una vez.
    rows = [flat(10_000), flat(10_000), (10_000, 10_100, 10_000, 10_000), flat(10_000)]
    trims = ohlc_catalog(tmp_path / "trims", rows)
    r, said = turned(trims, "BUY 1.00000", "SELL 10.99000 @ 10001")
    assert r.extra_metrics["orders_margin_canceled"] == 1
    assert [r.extra_metrics[k] for k in (names[0], names[3])] == [1, 1]
    assert r.equity.position.iloc[-1] == pytest.approx(-9.97, abs=0.01)
    assert "1 turn was rejected or trimmed for margin" in said["isolated_turns_short"]
    # La única del run, rechazada: no hay vuelta que contar, pero lo dice (revisor de la 3f, m1).
    r, said = turned(cfg.data.catalog, "BUY 1.00000", "SELL 12.00000")
    assert r.extra_metrics["orders_margin_rejected"] == 1
    assert [r.extra_metrics[k] for k in names] == [0, 0.0, 0.0, 1]
    assert list(said) == ["isolated_turns_short"]
    assert said["isolated_turns_short"].startswith("1 order was rejected or trimmed for margin")
    assert "Close with one order and open with another" in said["isolated_turns_short"]
    # Y si el run se liquida: la vuelta entra bien, y el precio sube hasta el corto.
    up = make_catalog(tmp_path / "up", [10_000.0, 10_000.0, 10_000.0, 11_500.0])
    r, said = turned(up, "BUY 1.00000", "SELL 1.50000")
    assert r.liquidation is not None and r.extra_metrics["isolated_turns_short"] == 0
    assert "and the run was liquidated: that is where" in said["isolated_turns_short"]
    assert "the result can change far more than those figures" in said["isolated_turns_short"]


@pytest.mark.parametrize("short", [False, True])
def test_a_limit_that_waited_through_a_turn_is_trimmed_to_what_is_left(
    tmp_path: Path, short: bool
) -> None:
    # Principal, 2026-12-28. A 10x con 10 000 y 10 pb de deslizamiento: un largo de 1 y una venta de
    # 5 esperando a 10 050. Vender 5,92 a mercado cierra 1 y abre 4,92. Al enviarla cuentan los dos
    # márgenes, con el colchón: 4 944,60 + 5 025, y caben en 9 985,50. Sus costes son 14,50 por BTC,
    # 85,84, y al llegar el precio a la límite quedan 9 899,66 para 4 920 + 5 025: se recorta.
    if short:  # el espejo: la compra, a 9 950
        rows = [flat(10_000), flat(10_000), (10_000, 10_000, 9_900, 10_000), flat(10_000)]
        orders, asked = ("SELL 1.00000;BUY 5.00000 @ 9950", "BUY 5.97000"), 9.97
    else:
        rows = [flat(10_000), flat(10_000), (10_000, 10_100, 10_000, 10_000), flat(10_000)]
        orders, asked = ("BUY 1.00000;SELL 5.00000 @ 10050", "SELL 5.92000"), 9.92
    cfg = run_config(ohlc_catalog(tmp_path, rows), 10, 1, 10)
    r = runner.run(
        dataclasses.replace(
            cfg,
            account=dataclasses.replace(cfg.account, margin_mode="isolated"),
            strategy=config.Strategy(f"{__name__}:Orders", {"orders": orders}),
        )
    )
    figures = r.extra_metrics
    assert (figures["orders_margin_rejected"], figures["orders_margin_canceled"]) == (0, 1)
    assert figures["isolated_turns"] == 1 and r.liquidation is None
    turned, filled = abs(r.equity.position.iloc[1]), abs(r.equity.position.iloc[2])
    assert turned == pytest.approx(asked - 5) and turned + 4.9 < filled < asked - 0.04
    # Nunca saldo negativo, ni margen que no esté en la cuenta; y se llena todo lo que cabía.
    free = r.equity.balance - r.equity.isolated_margin
    assert (r.equity.isolated_margin > 0).all() and (free >= 0).all()
    assert free.iloc[2] < 1


def test_no_liquidation_below_the_threshold(tmp_path: Path) -> None:
    # 9,95024 BTC (a 10x la Hold compra un 0,5 % menos que 10): liquidaría a ~9 113.
    closes = [10_000.0, 9_500.0, 9_200.0, 9_150.0, 10_000.0]
    cfg = run_config(make_catalog(tmp_path, closes), leverage=10, exposure=10)
    assert runner.run(cfg).liquidation is None


@pytest.mark.parametrize("margin_mode", ["isolated", "cross"])
@pytest.mark.parametrize("leverage", [1, 8, 9, 20, 40])
def test_a_hold_at_full_leverage_fits_at_any_leverage(
    tmp_path: Path, margin_mode: str, leverage: float
) -> None:
    # La frontera, exposure = leverage, con los costes por defecto: la Hold calcula su tamaño al
    # cierre con el colchón de envío y la orden cabe justa, porque Hyperliquid no cuenta la
    # comisión. Desde 9x lo que cuesta entrar (6 pb del nocional) es más que el colchón (0,5 % de
    # la equity) y la exposición al cierre queda por encima del apalancamiento: no es una orden
    # sin margen, y nada lo avisa (P1 = b: `entries_over_leverage`, que lo contaba, se retiró).
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 6), leverage, leverage, slippage_bps=1.5)
    account = dataclasses.replace(cfg.account, margin_mode=margin_mode)
    r = runner.run(dataclasses.replace(cfg, account=account))
    m = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, leverage, r.liquidation)
    assert list(r.tables["orders"].status) == ["FILLED"]
    assert r.extra_metrics["orders_margin_rejected"] == 0 and not r.liquidation
    assert "orders_margin_rejected" not in {w["code"] for w in r.warnings}
    assert (m["exposure_max"] > leverage) == (leverage >= 9)
    assert m["exposure_max"] == pytest.approx(leverage, rel=3e-2)  # 40,77 a 40x
    assert "entries_over_leverage" not in m


def test_underwater_spells() -> None:
    ts = pd.date_range(T0, periods=7, freq="1h")
    curve = pd.Series([10_000, 11_000, 10_500, 10_800, 11_000, 12_000, 11_500], index=ts)
    held = pd.Series([3600.0] * 6 + [0.0])  # cada muestra dura hasta la siguiente; la última, 0
    u = metrics.underwater(curve, 10_000, held)
    assert u["underwater_max_days"] == pytest.approx(round(3 / 24, 2))
    assert u["underwater_share"] == pytest.approx(2 / 6)  # 2 de 6 horas; la última no dura


def test_a_curve_that_starts_below_the_capital_is_underwater_from_the_start() -> None:
    # El capital cuenta como máximo: sin él, las dos primeras horas no estarían bajo el agua y
    # el drawdown se mediría desde 9 500, no desde 10 000 (Auditoría, Au-3). Todo dentro de un
    # mismo día: con rentabilidades diarias, el drawdown saldría del −1 % del cierre del día.
    ts = pd.date_range(T0 + pd.Timedelta("1h"), periods=4, freq="1h")
    curve = pd.Series([9_500.0, 9_800.0, 10_100.0, 9_900.0], index=ts)
    held = pd.Series([3600.0] * 3 + [0.0])
    u = metrics.underwater(curve, 10_000, held)
    assert u["underwater_share"] == pytest.approx(2 / 3)
    assert u["underwater_max_days"] == pytest.approx(round(2 / 24, 2))
    assert metrics.max_drawdown(curve, 10_000) == pytest.approx(-0.05)


def test_profit_factor_and_trade_stats() -> None:
    pnls = [10.0, -5.0, 3.0, -2.0, 0.0]
    assert metrics.profit_factor(pnls) == pytest.approx(13 / 7)
    assert metrics.profit_factor([1.0]) is None  # sin pérdidas: indefinido, no infinito
    assert metrics.pnl_stat(nt.WinRate(), pnls) == pytest.approx(2 / 5)
    # La Expectancy de Nautilus deja fuera de sus tasas de acierto y fallo las operaciones en
    # tablas, así que no es el PnL medio por operación; metrics.py usa la media.
    assert nt.Expectancy().calculate_from_realized_pnls(pnls) == pytest.approx(1.5)


def test_daily_returns_keep_the_first_day_and_add_none() -> None:
    curve = pd.Series(
        [10_100.0, 9_999.0, 10_198.98],
        index=pd.date_range(T0 + pd.Timedelta("12h"), periods=3, freq="1D"),
    )
    daily = metrics.daily_returns(curve, 10_000.0)
    assert daily.to_numpy() == pytest.approx([0.01, -0.01, 0.02])  # el primero, contra el capital
    assert list(daily.index) == list(pd.date_range(T0 + pd.Timedelta("1D"), periods=3, freq="1D"))
    # Acabar a medianoche no añade un día a cero.
    assert len(metrics.daily_returns(curve.shift(-12, freq="h"), 10_000.0)) == 3


def test_daily_stats_come_from_the_daily_returns() -> None:
    r = pd.Series([0.01, -0.01, 0.02, -0.01, 0.005])
    a = r.to_numpy()
    dev, sd = a - a.mean(), a.std(ddof=0)
    stats = metrics.daily_stats(r)
    assert stats["daily_obs"] == 5
    assert stats["daily_skew"] == pytest.approx(np.mean(dev**3) / sd**3)
    assert stats["daily_kurtosis"] == pytest.approx(np.mean(dev**4) / sd**4)  # cruda
    assert stats["psr"] == pytest.approx(
        selection.psr(float(a.mean() / sd), 5, stats["daily_skew"], stats["daily_kurtosis"])
    )
    flat = metrics.daily_stats(pd.Series([0.0, 0.0, 0.0]))
    assert flat == {"psr": None, "daily_obs": 3, "daily_skew": None, "daily_kurtosis": None}


@pytest.mark.parametrize("leverage", [0.5, 2.5, 41])
def test_leverage_must_fit_the_venue(leverage: float) -> None:
    with pytest.raises(ValueError, match="leverage"):
        config.from_dict(
            {"name": "x", "family": "x", "data": {"instrument": "X", "bar": "1h"},
             "strategy": {"path": "m:C"}, "account": {"leverage": leverage}}
        )  # fmt: skip


@pytest.mark.parametrize(
    "account", [{"margin_mode": "isolate"}, {"margin_mode": "isolated", "isolated_margin": 20_000}]
)
def test_margin_mode_is_checked(account: dict) -> None:
    with pytest.raises(ValueError, match="margin"):
        config.from_dict(
            {"name": "x", "family": "x", "data": {"instrument": "X", "bar": "1h"},
             "strategy": {"path": "m:C"}, "account": account}
        )  # fmt: skip


def test_configs_of_older_versions_still_load() -> None:
    old = {"name": "x", "family": "x", "data": {"instrument": "X", "bar": "1h"},
           "strategy": {"path": "m:C"}, "venue": {"funding_fallback_rate": 0.0000125}}  # fmt: skip
    assert config.from_dict(old).venue == config.Venue()


RULES_BASE = {"name": "x", "family": "x", "data": {"instrument": "X", "bar": "1h"},
              "strategy": {"path": "m:C"}}  # fmt: skip


def test_the_rules_of_a_config_are_those_in_force_unless_it_brings_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Tanda B del punto 4: las reglas oficiales de Hyperliquid salen de la tabla con fecha.
    today = hl_rules.current()
    cfg = config.from_dict(RULES_BASE)
    assert cfg.to_dict()["rules"] == hl_rules.values(today)  # los cinco valores, sin fechas
    # Un `[rules]` a mano pisa lo que traiga, sobre la fila en vigor.
    stressed = config.from_dict(RULES_BASE | {"rules": {"taker_fee": 0.001}})
    assert stressed.rules == dataclasses.replace(cfg.rules, taker_fee=0.001)
    with pytest.raises(TypeError, match="since"):
        config.from_dict(RULES_BASE | {"rules": {"since": "2025-05-05"}})
    # Una fila nueva en la tabla: la toman las configs que se construyan desde entonces.
    new = today | {"since": "2026-12-01", "taker_fee": 0.0005}
    monkeypatch.setattr(hl_rules, "rows", lambda path=None: [today, new])
    assert config.from_dict(RULES_BASE).rules.taker_fee == 0.0005
    assert config.RunConfig("x", "x", cfg.data, cfg.strategy).rules.taker_fee == 0.0005
    assert config.from_dict(RULES_BASE | {"rules": {"maker_fee": 0.0}}).rules == (
        dataclasses.replace(config.Rules(**hl_rules.values(new)), maker_fee=0.0)
    )

    def broken(path: Path | None = None) -> list[dict]:
        raise ValueError("the table is broken")

    # Una config guardada trae las cinco: se repite con ellas, sin leer la tabla.
    monkeypatch.setattr(hl_rules, "rows", broken)
    assert config.from_dict(cfg.to_dict()) == cfg
    assert dataclasses.replace(cfg, name="y").rules == cfg.rules
    with pytest.raises(ValueError, match="the table is broken"):
        config.from_dict(RULES_BASE)


def test_the_leverage_is_checked_against_the_max_of_its_rules() -> None:
    account = {"account": {"leverage": 30}}
    assert config.from_dict(RULES_BASE | account).account.leverage == 30
    with pytest.raises(ValueError, match="leverage 30 is not an integer in \\[1, 20\\]"):
        config.from_dict(RULES_BASE | account | {"rules": {"max_leverage": 20}})
    high = {"account": {"leverage": 50}}
    with pytest.raises(ValueError, match="leverage 50 is not an integer in \\[1, 40"):
        config.from_dict(RULES_BASE | high)
    assert config.from_dict(RULES_BASE | high | {"rules": {"max_leverage": 50}})


def test_a_config_from_before_the_rules_table_keeps_the_rules_it_ran_with() -> None:
    venue = {"taker_fee": 0.0007, "maker_fee": 0.0002, "max_leverage": 50.0,
             "maintenance_margin": 0.01, "size_increment": "0.0001",
             "slippage_bps": 2.0}  # fmt: skip
    cfg = config.from_dict(RULES_BASE | {"venue": venue})
    assert cfg.rules == config.Rules(0.0007, 0.0002, 50.0, 0.01, "0.0001")
    assert cfg.venue == dataclasses.replace(config.Venue(), slippage_bps=2.0)
    # Con solo algunas (un TOML viejo con `[venue] taker_fee`), el resto de la fila en vigor.
    partial = config.from_dict(RULES_BASE | {"venue": {"taker_fee": 0.0}})
    assert partial.rules == dataclasses.replace(config.current_rules(), taker_fee=0.0)
    # Lo que diga `rules` manda sobre lo que quede en `venue`.
    both = RULES_BASE | {"venue": {"taker_fee": 0.0}, "rules": {"taker_fee": 0.001}}
    assert config.from_dict(both).rules.taker_fee == 0.001


def test_saved_configs_without_margin_mode_repeat_as_cross(tmp_path: Path) -> None:
    old = {"name": "x", "data": {"instrument": "X", "bar": "1h"}, "strategy": {"path": "m:C"},
           "account": {"capital": 1000.0, "leverage": 3}}  # fmt: skip
    path = tmp_path / "config.json"
    path.write_text(json.dumps(old))
    with pytest.warns(UserWarning) as caught:
        cfg = config.load(path, family="x")  # tampoco tenían familia
    assert {str(w.message).split()[3] for w in caught} == {
        "margin_mode,", "execution_bar,", "slippage_bps,", "funding_proxy_instrument,",
        "funding_proxy_factor,", "funding_proxy_intercept,",
    }  # fmt: skip
    assert (cfg.venue.funding_proxy_instrument, cfg.venue.funding_proxy_factor) == ("", 0.0)
    assert cfg.venue.funding_proxy_intercept == 0.0000125  # la tasa fija asumida entonces
    assert (cfg.account.margin_mode, cfg.data.execution_bar) == ("cross", "1h")  # como se ejecutó
    new = config.from_dict({**old, "family": "x"})
    assert new.account.margin_mode == "isolated"  # una config nueva: el defecto
    assert new.to_dict()["account"]["margin_mode"] == "isolated"  # se guarda


def test_the_family_is_mandatory_and_never_changed(tmp_path: Path) -> None:
    cfg = {"name": "x", "data": {"instrument": "X", "bar": "1h"}, "strategy": {"path": "m:C"}}
    with pytest.raises(ValueError, match="without family"):
        config.from_dict(cfg)
    with pytest.raises(ValueError, match="family cannot be empty"):
        config.from_dict({**cfg, "family": " "})
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config.from_dict({**cfg, "family": "a"}).to_dict()))
    with pytest.raises(ValueError, match="family 'a', not 'b'"):
        config.load(path, family="b")
    assert config.load(path, family="a").family == "a"
    toml = tmp_path / "c.toml"
    toml.write_text('name = "x"\n[data]\ninstrument = "X"\nbar = "1h"\n[strategy]\npath = "m:C"\n')
    with pytest.raises(ValueError, match="without family"):
        config.load(toml)
    assert config.load(toml, family="b").family == "b"


def test_store_round_trip(tmp_path: Path) -> None:
    cfg = run_config(make_catalog(tmp_path / "catalog", [10_000.0] * 5), leverage=1, exposure=1)
    r = runner.run(cfg)
    m = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 1, r.liquidation)
    (tmp_path / "runs" / ".half-written.partial").mkdir(parents=True)  # un run a medio guardar
    run_dir = store.save(tmp_path / "runs", r, m)

    stored = config.load(run_dir / "config.json")
    assert stored == r.config  # la config guardada repite la ejecución...
    assert (stored.data.start, stored.data.end) == (  # ...con las mismas barras, aunque haya más
        (T0 + pd.Timedelta("1h")).isoformat(),
        (T0 + pd.Timedelta("6h")).isoformat(),
    )
    assert runner.run(stored).equity.equals(r.equity)
    run = json.loads((run_dir / "run.json").read_text())
    assert run["warnings"] == r.warnings and "1h" in r.warnings[0]["text"]  # se ejecuta en 1h
    assert r.extra_metrics == {
        "execution_bar": "1h",
        "coarse_execution": True,
        "unwatched_minutes": 0.0,
        "limits_skipped": 0,
        "orders_margin_rejected": 0,
        "orders_margin_canceled": 0,
        "strategy_stopped": False,
        "strategy_stop_reason": None,
        "strategy_stop_ts": None,
    }
    kinds = {d["path"].split("/")[-3] for d in run["data"]}
    assert kinds == {"bar", "crypto_perpetual", "funding_rate_update"}
    index = store.load_index(tmp_path / "runs")
    assert list(index.run_id) == [run_dir.name]
    page = report.write(run_dir).read_text()
    assert run_dir.name in page and "Equity (USDC)" in page
    total_return = metric_help.format_metric(m["total_return"], "total_return")
    assert f"<span>Total return</span><b>{total_return}</b>" in page
    assert index.param_exposure.iloc[0] == 1
    assert index.equity_end.iloc[0] == pytest.approx(m["equity_end"])


def test_a_run_without_trades_has_metrics_and_shows_in_the_panel(tmp_path: Path) -> None:
    # Hold con exposición 0 no compra nunca: runner.trades da la tabla vacía, sin tipos.
    cfg = run_config(make_catalog(tmp_path / "catalog", [10_000.0] * 5), leverage=1, exposure=0)
    run_dir = sweep.execute(cfg, tmp_path / "runs")

    m = json.loads((run_dir / "metrics.json").read_text())
    assert m["trades"] == 0
    assert m["net_pnl"] == 0 and m["commissions"] == 0 and m["time_in_market"] == 0
    for name in ("win_rate", "profit_factor", "expectancy", "expectancy_return"):
        assert m[name] is None, name
    assert pd.read_parquet(run_dir / "trades.parquet").empty
    client = TestClient(create_app(tmp_path), base_url="http://127.0.0.1:5173")
    run = client.get(f"/api/runs/{run_dir.name}").json()
    assert run["metrics"]["trades"] == 0 and run["open_positions"] == 0
    trades = client.get(f"/api/runs/{run_dir.name}/tables/trades").json()
    assert trades["closed"] == [] and len(trades) == len(runner.TRADE_COLUMNS)
    fills = client.get(f"/api/runs/{run_dir.name}/tables/fills").json()
    assert all(values == [] for values in fills.values())  # sin filas (ni columnas útiles)
    # Sin fills, el run los guarda sin columnas: el gráfico sale igual, sin ninguno.
    chart = client.get(f"/api/runs/{run_dir.name}/chart", params={"tf": "1h"}).json()
    assert len(chart["candles"]["time"]) == 5
    assert chart["fills"] == {"time": [], "fill": [], "ts_event": []}
    assert chart["warnings"] == []
    # Y su informe, con las métricas nulas de verdad.
    page = report.write(run_dir).read_text()
    assert "Price and fills" in page and "Cumulative costs" in page


@pytest.mark.skipif(shutil.which("git") is None, reason="sin git")
def test_untracked_names_with_accents_are_kept_as_they_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ni un GIT_DIR heredado que lo lleve a otro repo, ni la config global o del sistema.
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True)  # fmt: skip
    (tmp_path / "estrategia_sin_tildes.py").touch()
    (tmp_path / "señal con espacio.py").touch()
    monkeypatch.setattr(store, "REPO", tmp_path)
    state = store.git_state()
    assert state["dirty"] is True
    # Sin -z, git lo daría entre comillas y escapado: "se\303\261al con espacio.py".
    assert sorted(state["untracked"]) == ["estrategia_sin_tildes.py", "señal con espacio.py"]


def test_every_metric_is_described_and_only_those(tmp_path: Path) -> None:
    cfg = run_config(make_catalog(tmp_path / "catalog", [10_000.0] * 5), leverage=1, exposure=1)
    r = runner.run(cfg)
    m = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 1, r.liquidation)
    grid = GridNeutral(
        GridNeutralConfig(
            instrument_id=INST.id, bar_type=BarType.from_str(f"{INST.id}-1-MINUTE-LAST-EXTERNAL"),
            lower=50_000.0, upper=60_000.0, budget=1000.0, leverage=3.0,
        )
    )  # fmt: skip
    reporting = {
        cls
        for module in pkgutil.walk_packages(cayiforge.strategies.__path__, "cayiforge.strategies.")
        for _, cls in inspect.getmembers(importlib.import_module(module.name), inspect.isclass)
        if hasattr(cls, "report_metrics")
    }
    assert {cls.__name__ for cls in reporting} == {"GridNeutral", "Hold", "SmaCross"}, (
        "otra estrategia da métricas: instánciala también aquí"
    )
    # Hold y SmaCross dan las mismas: si se pararon y por qué. Sin importarlas arriba: una
    # estrategia importada antes de tomar su hash deja sus runs sin poder apuntarse.
    stopped = {
        frozenset(
            cls(
                getattr(importlib.import_module(cls.__module__), f"{cls.__name__}Config")(
                    instrument_id=INST.id, bar_type=grid.config.bar_type
                )
            ).report_metrics()
        )
        for cls in reporting - {GridNeutral}
    }
    assert stopped == {frozenset({"strategy_stopped", "strategy_stop_reason", "strategy_stop_ts"})}
    # Las del reparto del grid y las del hold no van en metrics.json: grid_pnl.py y hold_ref.py
    # las calculan al leer el run.
    read_time = set(grid_pnl.METRICS) | set(hold_ref.METRICS)
    # Y las que solo lleva un run en el modo de incubación (revisor del paso 2, m-6).
    incubated = runner.simulate(runner.prepare(cfg, incubation=True), "incubation", T0)
    only_incubating = set(incubated.extra_metrics) - set(r.extra_metrics)
    assert only_incubating == {
        "incubation",
        "gap_minutes_coarse",
        "gap_closes_flat",
        "gap_minutes_unexecuted",
    }
    assert gap_metrics(incubated) == (0, 0, 0, 0) and incubated.warnings == r.warnings
    # La de un run que da la vuelta a una posición aislada de un solo fill, con uno que lo hace.
    turned = orders_run(
        make_catalog(tmp_path / "turned", [10_000.0] * 4), ("BUY 0.10000", "SELL 0.20000"),
        margin_mode="isolated",
    )  # fmt: skip
    only_turning = set(turned.extra_metrics) - set(r.extra_metrics)
    assert only_turning == set(margin.Turns(count=1).metrics())
    # Y las de un run que envía stops o takes (sus tests, en test_stop_fills.py).
    with_stops = set(stops.Tally(used=True, stopped=True, answers=1, unprotected=1).metrics())
    computed = set(m) | set(r.extra_metrics) | set(grid.report_metrics()) | read_time | with_stops
    computed |= only_incubating | only_turning
    described = set(metric_help.METRICS)
    assert computed - described == set(), "sin describir en metric_help.py"
    assert computed & metric_help.LEGACY == set(), "una métrica de runs antiguos se calcula"
    assert described - computed - metric_help.LEGACY == set(), (
        "descritas en metric_help.py pero ya no se calculan"
    )
    kinds = {d.kind for d in metric_help.METRICS.values()}
    assert kinds <= set(metric_help.FORMATS), "un kind de METRICS no está en FORMATS"
    # La ficha del panel (metricRows en main.ts) abre un grupo cada vez que cambia.
    groups = [
        group for group, _ in itertools.groupby(m.group for m in metric_help.METRICS.values())
    ]
    assert len(groups) == len(set(groups)), f"grupos partidos en METRICS: {groups}"


def test_metrics_format_like_the_panel() -> None:
    f = metric_help.format_metric
    assert f(0.058979, "total_return") == "+5.90%"
    assert f(-0.0555, "max_drawdown") == "-5.55%"
    assert f(0.00125, "total_return") == "+0.13%"  # hacia fuera, como Intl; round() daría 0.12
    assert f(-1.89095, "total_return") == "-189.10%"
    assert f(-8950.912, "net_pnl") == "-8,950.91\u00a0USDC"
    assert f(1.3967, "exposure_max") == "1.40×"
    assert f(7.23, "underwater_max_days") == "7.2\u00a0d"
    assert f(-0.00001, "net_pnl") == "0.00\u00a0USDC"  # redondeado a cero, sin signo
    assert f(False, "liquidated") == "no"
    assert f("2024-09-01T02:00:00+02:00", "start") == "2024-09-01 00:00 UTC"
    assert f(None, "profit_factor") == f(float("nan"), "profit_factor") == "—"
    assert f("1m", "execution_bar") == "1m"


def test_sizes_use_the_hyperliquid_lot(tmp_path: Path) -> None:
    # Binance opera BTC en lotes de 0,001 y Hyperliquid de 0,00001: se simula el de Hyperliquid.
    # La Hold compra su equity al precio con colchón: 10 000 / (30 000 × 1,005), hacia abajo.
    cfg = run_config(make_catalog(tmp_path, [30_000.0] * 3), leverage=1, exposure=1)
    assert runner.run(cfg).trades.quantity.iloc[0] == 0.33167
    exact_cfg = run_config(make_catalog(tmp_path / "exact", [30_000.0] * 3), 2, exact(1))
    assert runner.run(exact_cfg).trades.quantity.iloc[0] == 0.33333


class LimitAtConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType
    price: float
    side: str = "BUY"
    post_only: bool = True
    quantity: str = "1.00000"
    market_first: str = ""  # si no es "", compra antes esa cantidad a mercado
    close_on_stop: bool = False  # al acabar, cierra la posición a mercado, como GridNeutral


class LimitAt(Strategy):
    """Pone una sola límite en `price` con la primera barra y la deja estar."""

    def on_start(self) -> None:
        self.subscribe_bars(self.config.bar_type)

    def on_stop(self) -> None:
        if self.config.close_on_stop:
            self.close_all_positions(self.config.instrument_id)

    def on_bar(self, bar: Bar) -> None:
        if not self.cache.orders():
            if self.config.market_first:
                qty = Quantity.from_str(self.config.market_first)
                self.submit_order(
                    self.order_factory.market(self.config.instrument_id, OrderSide.BUY, qty)
                )
            order = self.order_factory.limit(
                self.config.instrument_id,
                OrderSide[self.config.side],
                Quantity.from_str(self.config.quantity),
                Price(self.config.price, bar.close.precision),
                post_only=self.config.post_only,
            )
            self.submit_order(order)


def ohlc_catalog(
    path: Path, rows: Sequence[tuple[float, float, float, float]], volume: float = 1000.0
) -> str:
    """Crea un catálogo con barras horarias de OHLC dado (para huecos y toques exactos)."""
    return make_catalog(path, [r[3] for r in rows], ohlc=rows, volume=volume)


def limit_run(path: str, leverage: float = 1, **params: float | str | bool) -> runner.Result:
    """Ejecuta LimitAt sobre un catálogo, con slippage para ver que a las límites no se aplica."""
    cfg = run_config(path, leverage, 1, slippage_bps=1.5)
    return runner.run(
        dataclasses.replace(cfg, strategy=config.Strategy(f"{__name__}:LimitAt", params))
    )


def test_a_limit_fills_only_when_the_price_goes_through_it(tmp_path: Path) -> None:
    # La orden espera desde el primer cierre (10 000). La 2.ª barra toca 9 900 justo: sin fill
    # (podría ser la última de la cola). La 3.ª baja más: llena a 9 900, como maker.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 9_900, 9_950),
            (9_950, 9_950, 9_880, 9_890)]  # fmt: skip
    r = limit_run(ohlc_catalog(tmp_path, rows), price=9_900.0)
    (fill,) = r.fills.itertuples()
    assert fill.ts_event == T0 + pd.Timedelta("3h")
    assert (fill.price, fill.liquidity_side) == (9_900.0, "MAKER")
    assert fill.commission == pytest.approx(9_900 * 0.00015)
    assert fill.slippage == 0.0


def test_the_matching_asks_the_fill_model_of_the_venue_for_each_limit_it_fills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # El gancho del modelo de llenado (venue.MarginFillModel), por el que el simulador decide con
    # qué liquidez se llena cada límite: Nautilus lo consulta al llenarla, con la orden y la
    # cuenta de ese instante. Si un Nautilus nuevo dejara de consultarlo, este test falla.
    asked: list[tuple[str, float, float | None]] = []
    hook = venue.MarginFillModel.get_orderbook_for_fill_simulation

    def spy(
        model: venue.MarginFillModel, instrument: Instrument, order: Order, bid: Price, ask: Price
    ) -> OrderBook | None:
        asked.append((order.order_type.name, order.leaves_qty.as_double(), model.module.close))
        return hook(model, instrument, order, bid, ask)

    monkeypatch.setattr(venue.MarginFillModel, "get_orderbook_for_fill_simulation", spy)
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 9_880, 9_890)]
    r = limit_run(ohlc_catalog(tmp_path, rows), price=9_900.0)
    assert asked == [("LIMIT", 1.0, 9_890.0)]
    assert list(r.fills.price) == [9_900.0]


def test_a_gap_through_a_limit_fills_at_the_limit(tmp_path: Path) -> None:
    # La 2.ª barra abre a 9 800, bajo la compra que espera a 9 900: llena a 9 900, nunca al
    # 9 800 mejor que sugeriría el hueco.
    rows = [(10_000, 10_000, 10_000, 10_000), (9_800, 9_850, 9_700, 9_750)]
    r = limit_run(ohlc_catalog(tmp_path, rows), price=9_900.0)
    assert list(r.fills.price) == [9_900.0]


def test_liquidation_after_a_fill_inside_the_bar(tmp_path: Path) -> None:
    # 9 BTC comprados a 9 900 dentro de la 2.ª barra, que luego cae a 8 880. Antes de la barra no
    # había posición; tras el fill, la equity a 8 880 queda bajo el margen de mantenimiento.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 8_880, 8_950)]
    r = limit_run(ohlc_catalog(tmp_path, rows), leverage=10, price=9_900.0, quantity="9.00000")
    balance = 10_000 - 9 * 9_900 * 0.00015  # la comisión maker del fill
    p = (9 * 9_900 - balance) / (9 * (1 - 0.0125))  # 8 901,66, por encima de 2/3 del margen a 8 880
    liq = r.liquidation
    assert liq["after_fills"] and not liq["backstop"]
    assert liq["ts"] == (T0 + pd.Timedelta("2h")).value
    assert liq["price"] == pytest.approx(p)
    assert liq["equity"] == pytest.approx(9 * p * (0.0125 - FEE - 1.5e-4))
    assert list(r.fills.order_type) == ["LIMIT", "LIQUIDATION"]  # el fill de esa barra se queda
    (trade,) = r.trades.itertuples()
    assert trade.liquidated and trade.net_pnl == pytest.approx(liq["equity"] - 10_000)


def test_closing_on_stop_after_a_liquidation_changes_nothing(tmp_path: Path) -> None:
    # Liquidada en la barra en que llena (como el test anterior): el módulo ya cerró la posición,
    # pero Nautilus no lo sabe, y una estrategia que cierra al pararse la "cierra" otra vez. Ese
    # cierre no ocurrió: no llega a los fills ni a las cuentas (antes tumbaba el run).
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 8_880, 8_950)]
    catalog = ohlc_catalog(tmp_path, rows)
    runs = [
        limit_run(catalog, leverage=10, price=9_900.0, quantity="9.00000", close_on_stop=close)
        for close in (False, True)
    ]
    for name in ("fills", "trades", "equity", "funding"):
        pd.testing.assert_frame_equal(getattr(runs[0], name), getattr(runs[1], name))
    assert runs[0].liquidation == runs[1].liquidation
    orders = runs[1].tables["orders"]
    assert list(orders.after_liquidation) == [False, True]


def test_a_fill_the_simulator_did_not_see_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Como si Nautilus dejara de publicar un fill: el cierre al pararse llega al informe del motor
    # sin que el módulo lo anote, ni siquiera como posterior a la liquidación. No se pierde callado.
    charge = venue.HyperliquidModule.charge_slippage

    def blind(module: venue.HyperliquidModule, event: Event) -> None:
        if not module.liquidation:
            charge(module, event)

    monkeypatch.setattr(venue.HyperliquidModule, "charge_slippage", blind)
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 8_880, 8_950)]
    with pytest.raises(RuntimeError, match="did not see, from orders"):
        limit_run(
            ohlc_catalog(tmp_path, rows), leverage=10, price=9_900.0, quantity="9.00000",
            close_on_stop=True,
        )  # fmt: skip


def test_a_market_entry_is_not_checked_against_its_own_bar(tmp_path: Path) -> None:
    # Compra al cierre de una barra que antes había bajado a 9 000: tras la entrada el precio no
    # baja de 10 000, así que 10 BTC con 10 000 (a 11x: a 10x no caben con el colchón) deben
    # sobrevivir (antes se liquidaban por error).
    rows = [(10_000, 10_000, 9_000, 10_000)] + [(10_000, 10_000, 10_000, 10_000)] * 3
    cfg = run_config(ohlc_catalog(tmp_path, rows), leverage=11, exposure=1)
    plan = config.Strategy(f"{__name__}:Orders", {"orders": ("BUY 10.00000",)})
    r = runner.run(dataclasses.replace(cfg, strategy=plan))
    assert r.liquidation is None
    assert r.trades.quantity.iloc[0] == 10


def test_a_fill_already_under_the_margin_liquidates_at_the_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 85 BTC (85x) comprados a 9 900: bajo el margen de mantenimiento desde el propio fill. La
    # liquidación no puede cerrar a mejor precio que ese fill (9 907 según la fórmula). Con la
    # regla de margen esa orden ya no entra (a 40x caben ~40 BTC): aquí se apaga, para seguir
    # probando la liquidación de una posición que nace bajo el margen: con él y con el recorte al
    # llenarse.
    monkeypatch.setattr(venue.HyperliquidModule, "lacks_margin", lambda module, order: False)
    monkeypatch.setattr(venue.HyperliquidModule, "check_filled_margin", lambda module, e, c: None)
    monkeypatch.setattr(  # ni se recorta al llenarse
        venue.HyperliquidModule,
        "fill_book",
        lambda module, order: venue.limit_book(module.instrument, order, order.leaves_qty),
    )
    # Ni se prevé el camino de la barra, que la recortaría: fallaría al no dejar lo previsto.
    monkeypatch.setattr(venue.HyperliquidModule, "worse_way", lambda module, bar: None)
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 9_890, 9_895)]
    r = limit_run(ohlc_catalog(tmp_path, rows), leverage=40, price=9_900.0, quantity="85.00000")
    assert not r.liquidation["backstop"]
    assert r.liquidation["price"] == 9_900.0


def test_a_fill_already_under_the_margin_liquidates_at_the_last_fill_in_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Como el anterior, con dos compras de 7 BTC a 61 850 y 61 750, a los dos lados de 61 796,59,
    # donde se desborda la clave de orden del matching: Nautilus entrega primero la de abajo. Con
    # la primera la posición aún cabe en el mantenimiento; con las dos, ya no. El precio bajó por
    # 61 850 y luego por 61 750: la posición se completó en 61 750, y no puede cerrar mejor que
    # ahí. Antes se tomaba el último fill entregado (61 850). Solo se alcanza con la regla de
    # margen apagada: con ella, una posición nunca nace bajo el mantenimiento. Y sin `fill_book`
    # ni el camino de la barra, que harían llegar los fills en el orden de los precios
    # (`fill_earlier`): es la red de `note_resting_fill`, con el orden del motor a solas.
    monkeypatch.setattr(venue.HyperliquidModule, "lacks_margin", lambda module, order: False)
    monkeypatch.setattr(venue.HyperliquidModule, "check_filled_margin", lambda module, e, c: None)
    monkeypatch.setattr(
        venue.HyperliquidModule,
        "fill_book",
        lambda module, order: venue.limit_book(module.instrument, order, order.leaves_qty),
    )
    monkeypatch.setattr(venue.HyperliquidModule, "worse_way", lambda module, bar: None)
    rows = [(62_000.0,) * 4, (62_000.0, 62_000.0, 61_700.0, 61_720.0)]
    plan = ("BUY 7.00000 @ 61850;BUY 7.00000 @ 61750",)
    r = orders_run(ohlc_catalog(tmp_path, rows), plan, leverage=40)
    liq = r.liquidation
    assert liq is not None and liq["after_fills"] and liq["price"] == 61_750.0
    assert list(r.fills.price) == [61_750.0, 61_850.0, 61_750.0]


def test_coarse_execution_with_limits_or_leverage_warns(tmp_path: Path) -> None:
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 9_800, 9_850)]
    r = limit_run(ohlc_catalog(tmp_path, rows), leverage=10, price=9_900.0)
    assert r.extra_metrics["coarse_execution"]
    # Los tres de la ejecución gruesa, cada uno con su explicación para el panel (el de las
    # límites saltadas, en test_grid.py).
    codes = ["coarse_execution", "limits_on_strategy_bars", "high_leverage_coarse"]
    assert [w["code"] for w in r.warnings] == codes
    # El de las órdenes sin margen, en test_margin.py.
    # Y el de los huecos de un run en el modo de incubación, en sus tests (arriba). Los de los
    # stops, en test_stop_fills.py.
    others = {
        "limits_skipped",
        "orders_margin_rejected",
        "orders_margin_canceled",
        "grid_liquidation_before_stop",
        "gap_execution",
        "stops_on_candles",
        "stops_on_coarse_candles",
        "round_trips_past_stop",
        "position_without_its_stop",
        "isolated_turns",
        "isolated_turns_short",
    }
    assert set(codes) | others == set(metric_help.WARNINGS)


def test_a_post_only_limit_that_would_cross_is_rejected(tmp_path: Path) -> None:
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_100, 9_000, 10_000)]
    r = limit_run(ohlc_catalog(tmp_path, rows), price=10_500.0)  # una compra por encima del mercado
    assert r.fills.empty


class FlipConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType


class Flip(Strategy):
    """Compra 1 y luego vende 2 con una sola orden: da la vuelta a la posición."""

    def on_start(self) -> None:
        self.subscribe_bars(self.config.bar_type)

    def on_bar(self, bar: Bar) -> None:
        sizes = {0: (OrderSide.BUY, "1.00000"), 1: (OrderSide.SELL, "2.00000")}
        if (n := len(self.cache.orders())) in sizes:
            side, qty = sizes[n]
            order = self.order_factory.market(
                self.config.instrument_id, side, Quantity.from_str(qty)
            )
            self.submit_order(order)


def test_one_order_flipping_the_position_splits_its_costs(tmp_path: Path) -> None:
    # Compra 1 y vende 2 en una orden: la mitad cierra el largo y la otra mitad abre el corto.
    # A 2x: con 10 000 a 1x, 1 BTC al cierre más el colchón (10 050) no cabe.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 4), 2, 1, slippage_bps=1.5)
    r = runner.run(dataclasses.replace(cfg, strategy=config.Strategy(f"{__name__}:Flip")))
    assert list(r.trades.side) == ["long", "short"]
    assert list(r.trades.slippage) == pytest.approx([1.5 + 1.5, 1.5])
    assert list(r.trades.commissions) == pytest.approx([4.5 + 4.5, 4.5])


def test_costs_that_do_not_add_up_fail() -> None:
    trades = pd.DataFrame({"commissions": [1.0], "slippage": [1.0]})
    fills = pd.DataFrame({"commission": [1.0], "slippage": [2.0]})
    with pytest.raises(RuntimeError, match="slippage"):
        runner.check_cost_totals(trades, fills)


def test_an_order_the_simulator_does_not_model_fails_the_run(tmp_path: Path) -> None:
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), leverage=1, exposure=1)
    strat = config.Strategy(f"{__name__}:Orders", {"orders": ("BUY 0.50000 @ 9000 FOK",)})
    with pytest.raises(NotImplementedError, match="LIMIT with time in force FOK"):
        runner.run(dataclasses.replace(cfg, strategy=strat))


def test_thinning_keeps_peak_and_valley_in_order() -> None:
    n = 3 * report.MAX_POINTS  # tramos de 6 filas
    eq = pd.DataFrame({"ts": pd.date_range(T0, periods=n, freq="1min"), "exposure": 1.0})
    eq.loc[[n // 2 + 1, n // 2 + 3], "exposure"] = [3.0, -5.0]  # en el mismo tramo
    thin = report.thin(eq, "exposure")
    assert len(thin) <= report.MAX_POINTS
    assert thin.ts.is_monotonic_increasing
    peak, valley = (thin.ts[thin.exposure == v].item() for v in (3.0, -5.0))
    assert (peak, valley) == (eq.ts[n // 2 + 1], eq.ts[n // 2 + 3])


def test_thinning_cuts_the_line_where_there_are_no_values() -> None:
    n = 3 * report.MAX_POINTS
    eq = pd.DataFrame({"ts": pd.date_range(T0, periods=n, freq="1min"), "liq_distance": 0.3})
    eq.loc[600:1199, "liq_distance"] = None  # cien tramos sin posición
    thin = report.thin(eq, "liq_distance")
    gap = thin[thin.ts.between(eq.ts[600], eq.ts[1199])]
    assert len(gap) == 100 and gap.liq_distance.isna().all()
    assert thin.ts.is_monotonic_increasing and thin.liq_distance.notna().sum() > 0


def test_thinning_is_fast() -> None:
    n = 2_000_000  # unos cuatro años de 1m
    eq = pd.DataFrame(
        {
            "ts": pd.date_range(T0, periods=n, freq="1min"),
            "equity": np.random.default_rng(0).random(n),
        }
    )
    start = time.perf_counter()
    thin = report.thin(eq, "equity")
    assert time.perf_counter() - start < 1.0
    assert report.MAX_POINTS * 0.9 <= len(thin) <= report.MAX_POINTS


def test_a_run_without_fills_has_a_report(tmp_path: Path) -> None:
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_100, 9_000, 10_000)]
    r = limit_run(ohlc_catalog(tmp_path / "catalog", rows), price=10_500.0)  # rechazada
    assert r.fills.empty and "order_side" not in r.fills  # Nautilus la da sin columnas
    m = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 1, r.liquidation)
    page = report.write(store.save(tmp_path / "runs", r, m, index=False)).read_text()
    assert "Price and fills" in page and "Cumulative costs" in page


VENUE = {"size_increment": "0.00001", "taker_fee": 0.00045, "maker_fee": 0.00015,
         "max_leverage": 40.0, "maintenance_margin": 0.0125,
         "funding_instrument": "BTC-USD-PERP.HYPERLIQUID"}  # fmt: skip
PROXY = {"funding_proxy_instrument": "BTCUSDT-PERP.BINANCE", "funding_proxy_factor": 1.9}


@pytest.mark.parametrize(
    "venue, data, account, intercept",
    [
        # Las formas de config.json de los runs del registro (claves, con valores de ejemplo).
        # Antes del proxy: la tasa fija por hora de entonces (79d7, 0f1a, 8c40).
        ({"funding_fallback_rate": 0.0000125}, {}, {}, 0.0000125),
        # Con proxy y sin intercepto, que aún no existía: sin él (8a4e; con slippage, 3de5, ff96,
        # 4a18, beeb y d1ee). Son los 6 runs de Lg.
        (PROXY, {}, {}, 0.0),
        (PROXY | {"slippage_bps": 1.5}, {}, {}, 0.0),
        # Con intercepto: el suyo (d62e; con execution_bar, 5a94 y otros; con margin_mode, el
        # resto).
        (PROXY | {"slippage_bps": 1.5, "funding_proxy_intercept": 3e-6}, {}, {}, 3e-6),
        (PROXY | {"slippage_bps": 1.5, "funding_proxy_intercept": 0.0},
         {"execution_bar": "1h"}, {"margin_mode": "cross"}, 0.0),
    ],
)  # fmt: skip
def test_old_saved_configs_repeat_with_the_funding_they_ran_with(
    tmp_path: Path, venue: dict, data: dict, account: dict, intercept: float
) -> None:
    saved = {
        "name": "x",
        "data": {"instrument": "BTCUSDT-PERP.BINANCE", "bar": "1h", "catalog": "data/catalog"}
        | data,
        "strategy": {"path": "m:C", "params": {}},
        "account": {"capital": 10_000.0, "leverage": 3.0} | account,
        "venue": VENUE | venue,
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(saved))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # los avisos de las claves que faltan
        cfg = config.load(path, family="x")
    assert cfg.venue.funding_proxy_intercept == intercept
    proxy = "funding_proxy_instrument" in venue
    assert cfg.venue.funding_proxy_instrument == ("BTCUSDT-PERP.BINANCE" if proxy else "")
    assert cfg.venue.funding_proxy_factor == (1.9 if proxy else 0.0)
    # Y con las reglas de Hyperliquid que traía dentro de `venue`, de antes de la tabla con fecha.
    assert dataclasses.asdict(cfg.rules) == {k: VENUE[k] for k in hl_rules.VALUES}


def test_the_runner_and_the_hold_count_missing_execution_bars_alike() -> None:
    # Tres barras de 1h (la primera no cuenta) y minutos de la 2.ª y la 3.ª: a la 3.ª le faltan 58.
    hour, minute = 3_600, 60
    strategy = np.array([0, hour, 2 * hour], dtype="int64")
    minutes = np.array([minute * m for m in range(1, 61)] + [hour + minute, 2 * hour])
    c = runner.coverage(strategy, minutes.astype("int64"), hour, minute)
    assert (c.without, c.missing, c.expected) == (0, 58.0, 120)
    assert runner.coverage(strategy, minutes[:60].astype("int64"), hour, minute).without == 1
    assert runner.coverage(strategy, np.array([], dtype="int64"), hour, minute).without == 2
    # hold_ref se niega con la misma cuenta.
    btype = BarType.from_str("BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL")
    etype = BarType.from_str("BTCUSDT-PERP.BINANCE-1-MINUTE-LAST-EXTERNAL")
    s = 10**9  # de segundos a ns, como los ts_init
    bars, execs = pd.Series(0.0, index=strategy * s), pd.Series(0.0, index=minutes * s)
    with pytest.raises(ValueError, match="58 of 120"):
        hold_ref.check_coverage(bars, execs, btype, etype, max_unwatched=0.4)
    hold_ref.check_coverage(bars, execs, btype, etype, max_unwatched=0.5)
