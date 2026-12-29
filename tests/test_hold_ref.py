"""La referencia de hold (backtest/hold_ref.py): el hold en 1x, y el de tamaño fijo contra un run.

Backtests sobre catálogos inventados, con el registro de pruebas desviado (conftest.py). La curva
de tamaño fijo se compara al céntimo con un run de la estrategia Hold: es el guardián de lo que
hold_ref.py copia del simulador (el deslizamiento y el pago de funding), y si su fórmula cambia en
venue.py, estos tests fallan. El hold en 1x, el que se enseña, se comprueba a mano.

Desde la regla de margen (ronda 19), la estrategia Hold calcula su tamaño al cierre con el colchón
de envío y con `exposure` 1 compra un 0,5 % menos que `capital / cierre`, lo que compra la
referencia, que no se toca (Hd-7a: la vara nunca baja). El run del guardián pide por eso
`exact(1)` con apalancamiento 2 o más: la misma cantidad que la referencia, que a 1x no cabría.
"""

import dataclasses
import json
import shutil
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from nautilus_trader.model.data import BarType, FundingRateUpdate
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.backtest import config, hold_ref, metrics, runner, store
from cayiforge.backtest.venue import FundingPayment, sim_instrument
from cayiforge.data.bars import INTERVALS, candles_to_bars, resample
from cayiforge.panel.api import create_app
from test_backtest import HL, INST, T0, exact, make_catalog, run_config

CENT = 0.005  # al céntimo: medio céntimo de USDC


def minute_catalog(
    path: Path, hours: int, rate: float, missing: Sequence[int] = (), strategy: str = "1h"
) -> str:
    """Un catálogo con `hours` horas de velas de 1m (y las de `strategy`) y funding por hora.

    El precio es un paseo aleatorio fijo alrededor de 10 000; el funding de Hyperliquid, `rate`
    justo después de cada hora en punto (como paga Hyperliquid), desde la primera. `missing`: los
    minutos que le faltan al 1m, por su posición (las barras de `strategy` salen enteras).
    """
    opens = pd.date_range(T0, periods=hours * 60, freq="1min")
    rng = np.random.default_rng(7)
    close = 10_000 * np.exp(np.cumsum(rng.normal(0, 0.002, len(opens))))
    close = np.round(close, 1)
    open_ = np.concatenate([[close[0]], close[:-1]])
    candles = pd.DataFrame(
        {"open": open_, "high": np.maximum(open_, close) + 3, "low": np.minimum(open_, close) - 3,
         "close": close, "volume": 1000.0},
        index=opens,
    )  # fmt: skip
    catalog = ParquetDataCatalog(str(path))
    catalog.write_data([INST])
    minutes = candles.drop(candles.index[list(missing)])
    catalog.write_data(candles_to_bars(minutes, INST, INTERVALS["1m"]))
    bars = resample(candles, INTERVALS[strategy])
    catalog.write_data(candles_to_bars(bars, INST, INTERVALS[strategy]))
    hourly = pd.date_range(T0, periods=hours + 1, freq="1h") + pd.Timedelta("48ms")
    catalog.write_data(
        [
            FundingRateUpdate(instrument_id=HL, rate=Decimal(str(rate)), interval=60,
                              ts_event=int(ts), ts_init=int(ts))
            for ts in hourly.as_unit("ns").asi8
        ]
    )  # fmt: skip
    return str(path)


def saved_hold_run(tmp_path: Path, cfg: config.RunConfig) -> Path:
    """Ejecuta un run de Hold 1x con `cfg` y lo guarda como lo guarda `run`; da su directorio."""
    r = runner.run(cfg)
    assert r.liquidation is None
    m = metrics.compute(r.equity, r.trades, r.funding, cfg.account.capital, 1, r.liquidation)
    return store.save(tmp_path / "runs", r, m | r.extra_metrics)


def assert_same_as_the_run(run_dir: Path, root: Path) -> hold_ref.HoldReference:
    """Comprueba que el hold de tamaño fijo es, barra a barra y al céntimo, la curva del run."""
    hold = hold_ref.reference(run_dir, root)
    equity = pd.read_parquet(run_dir / "equity.parquet")
    assert hold.curve.ts.tolist() == equity.ts.tolist()
    fixed = hold.curve[hold_ref.FIXED_COLUMN].to_numpy()
    assert np.abs(fixed - equity.equity.to_numpy()).max() < CENT
    total = json.loads((run_dir / "metrics.json").read_text())["total_return"]
    assert abs(hold.fixed_size_return - total) * hold.capital < CENT
    return hold


def curve_by_hand(
    closes: list[float], rates: list[float], slippage_bps: float = 1.5
) -> pd.DataFrame:
    """Calcula `hold_curve` sobre barras horarias inventadas, sin catálogo ni run.

    El pago `i` de `rates` llega 48 ms tras el cierre de la barra `i`: vence en la siguiente y se
    paga con ese cierre.
    """
    cfg = run_config("unused", 1, 1, slippage_bps=slippage_bps)
    ts = (pd.date_range(T0, periods=len(closes), freq="1h") + pd.Timedelta("1h")).as_unit("ns")
    bars = pd.Series(closes, index=ts.asi8)
    funding: list[FundingPayment] = [
        (int(t) + 48_000_000, r, 1.0, False) for t, r in zip(ts.asi8, rates, strict=False)
    ]
    curve, _ = hold_ref.hold_curve(cfg, sim_instrument(INST, cfg), bars, bars, funding)
    return curve


def test_the_hold_kept_at_1x_pays_funding_selling_btc_and_buys_with_what_it_collects() -> None:
    # 1 BTC a 10 000: comisión 4,5 y deslizamiento 1,5, así que quedan 9 994 y la cuenta tiene
    # −6 USDC fuera de la posición (lo que costó entrar). El 1x lo mantiene: cada pago sale de BTC.
    curve = curve_by_hand([10_000.0, 10_500.0, 9_800.0, 11_000.0], [0.01, -0.02, 0.005])
    # Paga 100 (1 × 10 000 × 1 %) vendiendo 0,01 BTC; cobra 207,9 (0,99 × 10 500 × 2 %) y compra
    # 0,0198; paga 49,4802 (1,0098 × 9 800 × 0,5 %) vendiendo 0,005049.
    assert curve.hold_equity.tolist() == pytest.approx([9_994.0, 10_389.0, 9_890.04, 11_046.261])
    # Tras cada pago, el nocional sigue a 6 USDC de la equity, como tras la compra: ni deuda en
    # USDC ni más apalancamiento.
    units = [1.0, 0.99, 1.0098, 1.004751]
    assert ((curve.hold_equity + 6) / curve.mark).tolist() == pytest.approx(units)
    # El de tamaño fijo paga del margen y sigue con 1 BTC: 100, −210 y 49.
    assert curve.fixed_size_equity.tolist() == pytest.approx([9_994.0, 10_394.0, 9_904.0, 11_055.0])


@pytest.mark.parametrize("rate", [0.9, 1.5])
def test_the_hold_kept_at_1x_never_goes_below_zero(rate: float) -> None:
    # Funding absurdo (90 % o 150 % por pago): el de tamaño fijo se hunde en negativo; el de 1x
    # se encoge hasta no valer nada y se queda en cero.
    closes = [10_000.0] * 8
    curve = curve_by_hand(closes, [rate] * 7)
    assert curve.fixed_size_equity.iloc[-1] < -50_000
    assert (curve.hold_equity >= 0).all()
    assert curve.hold_equity.iloc[-1] == 0
    zero = int(np.argmax(curve.hold_equity.to_numpy() == 0))
    assert (curve.hold_equity.iloc[zero:] == 0).all()


@pytest.mark.parametrize("rates", [[], [0.0] * 3])
def test_without_funding_the_hold_kept_at_1x_is_the_fixed_size_one(rates: list[float]) -> None:
    curve = curve_by_hand([10_000.0, 10_500.0, 9_800.0, 11_000.0], rates)
    assert np.allclose(curve.hold_equity, curve.fixed_size_equity, rtol=0, atol=1e-9)


def test_the_hold_matches_a_hold_run_on_hourly_bars(tmp_path: Path) -> None:
    closes = [10_000.0, 10_100.0, 9_950.0, 10_300.0, 10_250.0, 10_400.0, 10_200.0, 10_350.0]
    catalog = make_catalog(tmp_path / "catalog", closes, funding_rate=0.0004)
    cfg = run_config(catalog, 2, exact(1), slippage_bps=1.5)
    hold = assert_same_as_the_run(saved_hold_run(tmp_path, cfg), tmp_path)
    assert hold.check == "ok"
    # Los largos pagan funding: el hold queda por debajo de lo que hizo el precio.
    assert hold.hold_return < hold.price_return


def test_without_funding_the_hold_kept_at_1x_is_a_hold_run(tmp_path: Path) -> None:
    closes = [10_000.0, 10_100.0, 9_950.0, 10_300.0]
    catalog = make_catalog(tmp_path / "catalog", closes, funding_rate=0.0)
    run_dir = saved_hold_run(tmp_path, run_config(catalog, 2, exact(1), slippage_bps=1.5))
    hold = assert_same_as_the_run(run_dir, tmp_path)
    equity = pd.read_parquet(run_dir / "equity.parquet").equity.to_numpy()
    assert np.abs(hold.curve.hold_equity.to_numpy() - equity).max() < CENT


def test_the_hold_matches_a_hold_run_executed_on_minutes(tmp_path: Path) -> None:
    # Barras de 1h para la estrategia y de 1m para ejecutar: el funding se paga con el cierre del
    # minuto de antes, que no está en la curva del run.
    # Un funding alto, para que pagar con otro cierre se note en céntimos.
    catalog = minute_catalog(tmp_path / "catalog", hours=12, rate=-0.003)
    cfg = run_config(catalog, 3, exact(1), slippage_bps=1.5, execution_bar="1m")
    run_dir = saved_hold_run(tmp_path, cfg)
    # Los pagos de las 01:00 a las 11:00 (el de las 12:00 vence tras la última barra).
    assert len(pd.read_parquet(run_dir / "funding.parquet")) == 11
    hold = assert_same_as_the_run(run_dir, tmp_path)
    assert hold.check == "ok"


def test_the_hold_matches_a_hold_run_with_the_proxy_paid_at_a_bar_close(tmp_path: Path) -> None:
    # Antes de Hyperliquid (desde la barra 15), el proxy de Binance por su factor, pagado a las 0,
    # 8 y 16 h exactas, como en el catálogo real (08:00:00.000): en el instante de un cierre. Vence
    # en esa barra, no en la siguiente (`pay_funding`: ts <= until_ns).
    closes = list(10_000 + 50 * np.sin(np.arange(30)))
    catalog = make_catalog(tmp_path / "catalog", closes, 0.0001, funding_from=15)
    binance = pd.date_range(T0, periods=5, freq="8h").as_unit("ns").asi8
    ParquetDataCatalog(catalog).write_data(
        [
            FundingRateUpdate(instrument_id=INST.id, rate=Decimal("0.0003"), interval=480,
                              ts_event=int(ts), ts_init=int(ts))
            for ts in binance
        ]
    )  # fmt: skip
    run_dir = saved_hold_run(tmp_path, run_config(catalog, 2, exact(1), slippage_bps=1.5))
    paid = pd.read_parquet(run_dir / "funding.parquet")
    assert paid.proxy.any() and not paid.proxy.all()
    assert_same_as_the_run(run_dir, tmp_path)


@pytest.mark.parametrize(
    "missing",
    [
        [5 * 60 - 1],  # el minuto que cierra las 05:00, dentro del run
        [12 * 60 - 1],  # el último, el que cierra el rango
        [60 - 1],  # el que cierra la primera barra: el run no tiene fila a las 01:00
    ],
)
def test_the_hold_matches_a_hold_run_with_execution_minutes_missing(
    tmp_path: Path, missing: list[int]
) -> None:
    # Como el run, valora con el último minuto que tiene hasta el cierre de la barra.
    catalog = minute_catalog(tmp_path / "catalog", hours=12, rate=-0.003, missing=missing)
    cfg = run_config(catalog, 3, exact(1), slippage_bps=1.5, execution_bar="1m")
    assert_same_as_the_run(saved_hold_run(tmp_path, cfg), tmp_path)


def test_the_hold_matches_a_hold_run_on_four_hour_bars_executed_on_minutes(tmp_path: Path) -> None:
    catalog = minute_catalog(tmp_path / "catalog", hours=24, rate=-0.003, strategy="4h")
    cfg = run_config(catalog, 3, exact(1), slippage_bps=1.5, execution_bar="1m")
    cfg = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, bar="4h"))
    assert_same_as_the_run(saved_hold_run(tmp_path, cfg), tmp_path)


def test_execution_minutes_lost_since_the_run_leave_no_hold(tmp_path: Path) -> None:
    # Como los minutos de Hyperliquid que ya no están: con una hora entera sin ellos, el run no se
    # podría repetir, y el hold no se calcula con otros datos que los suyos.
    catalog = minute_catalog(tmp_path / "catalog", hours=6, rate=-0.003)
    cfg = run_config(catalog, 3, exact(1), slippage_bps=1.5, execution_bar="1m")
    run_dir = saved_hold_run(tmp_path, cfg)
    shutil.rmtree(tmp_path / "catalog")
    minute_catalog(tmp_path / "catalog", hours=6, rate=-0.003, missing=range(120, 180))
    hold, shown = hold_ref.shown(run_dir, tmp_path)
    assert hold is None
    assert "the catalog no longer has what the run read" in str(shown["hold_check"])


def test_a_catalog_changed_since_the_run_is_said(tmp_path: Path) -> None:
    closes = [10_000.0, 10_100.0, 9_950.0, 10_300.0]
    catalog = make_catalog(tmp_path / "catalog", closes, funding_rate=0.0001)
    run_dir = saved_hold_run(tmp_path, run_config(catalog, 2, exact(1)))
    assert hold_ref.shown(run_dir, tmp_path)[1]["hold_check"] == "ok"
    # Con el panel abierto (la referencia ya calculada y guardada), la ingesta reescribe una vela
    # de dentro del run con otro precio (sin borrar el archivo, Nautilus no lo pisa).
    shutil.rmtree(tmp_path / "catalog" / "data" / "bar")
    changed = [*closes[:2], 9_900.0, closes[3]]
    make_catalog(tmp_path / "catalog", changed, funding_rate=0.0001)
    _, shown = hold_ref.shown(run_dir, tmp_path)
    assert shown["hold_check"] == hold_ref.DATA_CHANGED
    assert isinstance(shown["hold_return"], float)


def test_an_old_run_whose_bars_changed_is_said_too(tmp_path: Path) -> None:
    # Un run de antes de la huella (sin data_read_sha256): si el catálogo ya no tiene sus mismas
    # velas, lo dice igual; si las tiene, no se sabe.
    closes = [10_000.0, 10_100.0, 9_950.0, 10_300.0]
    catalog = make_catalog(tmp_path / "catalog", closes, funding_rate=0.0001)
    run_dir = saved_hold_run(tmp_path, run_config(catalog, 2, exact(1)))
    run = json.loads((run_dir / "run.json").read_text())
    del run["data_read_sha256"]
    (run_dir / "run.json").write_text(json.dumps(run))
    assert hold_ref.shown(run_dir, tmp_path)[1]["hold_check"] == hold_ref.DATA_UNKNOWN
    shutil.rmtree(tmp_path / "catalog" / "data" / "bar")
    opens = pd.date_range(T0, periods=len(closes), freq="1h")
    candles = pd.DataFrame(
        {"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1.0},
        index=opens,
    ).drop(opens[2])  # la ingesta perdió una vela de dentro del run
    ParquetDataCatalog(catalog).write_data(candles_to_bars(candles, INST, INTERVALS["1h"]))
    assert hold_ref.shown(run_dir, tmp_path)[1]["hold_check"] == hold_ref.DATA_CHANGED


def test_the_hold_runs_to_the_end_of_the_range_and_compares_with_the_run(tmp_path: Path) -> None:
    closes = [10_000.0, 10_500.0, 11_000.0]
    catalog = make_catalog(tmp_path / "catalog", closes, funding_rate=0.0)
    cfg = run_config(catalog, 2, exact(1))
    sma = config.Strategy("cayiforge.strategies.sma_cross:SmaCross", {"fast": 1, "slow": 2})
    run_dir = saved_hold_run(tmp_path, dataclasses.replace(cfg, strategy=sma))
    hold, shown = hold_ref.shown(run_dir, tmp_path)
    assert hold is not None
    # 1 BTC (10 000 USDC a 10 000) sube 1 000 y paga la comisión de entrada; sin funding.
    qty = 1.0
    expected = (qty * (11_000 - 10_000) - qty * 10_000 * 0.00045) / 10_000
    assert shown["hold_return"] == pytest.approx(expected)
    assert shown["price_return"] == pytest.approx(0.1)  # de 10 000 a 11 000
    total = json.loads((run_dir / "metrics.json").read_text())["total_return"]
    assert shown["excess_vs_hold"] == pytest.approx(total - expected)


def test_a_run_whose_catalog_is_gone_shows_why(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path / "catalog", [10_000.0, 10_100.0], funding_rate=0.0)
    run_dir = saved_hold_run(tmp_path, run_config(catalog, 2, exact(1)))
    shutil.rmtree(tmp_path / "catalog")
    hold_ref.cached.cache_clear()
    hold, shown = hold_ref.shown(run_dir, tmp_path)
    assert hold is None
    assert shown["hold_return"] == shown["price_return"] == shown["excess_vs_hold"]
    assert shown["hold_return"] == "not available"
    assert shown["hold_check"] == (
        f"not available: ValueError: the catalog at {catalog} has no {INST.id}"
    )


def test_the_panel_draws_the_hold_under_the_equity(tmp_path: Path) -> None:
    closes = [10_000.0, 10_100.0, 9_950.0, 10_300.0]
    catalog = make_catalog(tmp_path / "catalog", closes, funding_rate=0.0004)
    run_dir = saved_hold_run(tmp_path, run_config(catalog, 2, exact(1), slippage_bps=1.5))
    client = TestClient(create_app(tmp_path), base_url="http://127.0.0.1:5173")
    card = client.get(f"/api/runs/{run_dir.name}").json()["metrics"]
    hold = hold_ref.reference(run_dir, tmp_path)
    assert card["hold_check"] == "ok"
    assert card["hold_return"] == pytest.approx(hold.hold_return)
    total = json.loads((run_dir / "metrics.json").read_text())["total_return"]
    assert card["excess_vs_hold"] == pytest.approx(total - hold.hold_return)
    series = client.get(f"/api/runs/{run_dir.name}/chart?tf=1h&series=equity,hold_equity").json()
    drawn = series["series"]["hold_equity"]
    assert len(drawn) == len(closes)
    # La que se pinta es la de 1x, no la del run de Hold (de tamaño fijo).
    assert drawn == pytest.approx(hold.curve.hold_equity.tolist(), abs=CENT)
    assert drawn != pytest.approx(series["series"]["equity"], abs=CENT)


def test_closes_refuse_prices_that_are_not_16_bytes(tmp_path: Path) -> None:
    # Con la precisión estándar de Nautilus (8 bytes) se leería mal en silencio: mejor un motivo,
    # que llega a la ficha por `shown`.
    btype = BarType.from_str("BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL")
    folder = tmp_path / "data" / "bar" / str(btype)
    folder.mkdir(parents=True)
    table = pa.table(
        {"ts_init": pa.array([1, 2], pa.int64()), "close": pa.array([b"\0" * 8] * 2, pa.binary(8))}
    )
    pq.write_table(table.replace_schema_metadata({"price_precision": "1"}), folder / "x.parquet")
    catalog = SimpleNamespace(path=str(tmp_path))
    with pytest.raises(ValueError, match="fixed_size_binary\\[8\\], not as the 16-byte"):
        hold_ref.closes(catalog, btype, None, None)  # pyright: ignore[reportArgumentType]
