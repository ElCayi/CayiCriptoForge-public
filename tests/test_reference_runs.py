"""Runs de referencia: las tres configs de configs/backtest/, repetidas con el catálogo de verdad.

Fijan un hash de sus fills y unas pocas cifras, como los algoritmos de regresión de LEAN; entre
ellas el drawdown, que es lo que puede suspender una incubación, el Sharpe y el PSR (Au-3). Un
cambio del simulador que los mueva tiene que actualizarlos en el mismo commit, que dice
"cambia resultados: qué y por qué" (docs/backtest.md, "El hash del simulador"). Fijan también
`data_read_sha256`, para distinguir a la primera "cambió el dato" (una ingesta que reescribe
barras o funding ya guardados) de "cambió el simulador". Van con el registro de pruebas desviado
(conftest.py) y, sin catálogo, se saltan: pytest lo dice en una línea al final (conftest.py).
La del grid se repite además por la línea de comandos (`run`), comparando lo que guarda en disco:
cubre lo que el guardia por AST de __main__.py no ve, como el estado global del proceso. Y,
cortada a mitad, da el mismo pasado que entera, y la misma foto del motor en el corte: el recorte
de la guarda del bot de papel.

Las ventanas, fijas y dentro de lo que ya tiene el catálogo: la config de Hyperliquid no tiene
`end`, y la de BTCUSDT acaba en un mes que la ingesta aún podía completar.
"""

import dataclasses
import hashlib
import json
from pathlib import Path

import pandas as pd
import pytest

import fingerprint
from cayiforge.backtest import __main__ as cli
from cayiforge.backtest import config, metrics, paper, runner
from test_backtest import as_first_imported

REPO = Path(__file__).resolve().parents[1]
CATALOG = REPO / "data" / "catalog"
# Las columnas de fills.parquet que entran en el hash: las que ya había al fijarlo, para que una
# columna nueva no lo mueva sin que cambie ningún fill.
HASHED = [
    "ts_event", "client_order_id", "order_side", "order_type", "liquidity_side", "quantity",
    "price", "commission", "slippage",
]  # fmt: skip

# Archivo, ventana fija (None: la de la config) y lo esperado.
REFERENCES = {
    "grid_neutral_btcusdt.toml": (
        None,
        {
            "fills": 78,
            "fills_sha256": "d0f9d4960f8da370a3f314ce99cfa29f15e7d089492a5babb4acc2f2248eb387",
            "total_return": 0.058979,
            "max_drawdown": -0.055536,
            "sharpe": 3.083249,
            "psr": 0.832122,
            "net_pnl": 58.98,
            "funding": 6.5,
            "liquidated": False,
            "data_read_sha256": "0fa7a0dc5ed987a39d907eb9e7280f330f25197aaf3d70de9787ddb19e88aeb9",
        },
    ),
    "sma_cross_btcusdt_1h.toml": (
        ("2020-01-01", "2026-10-01"),
        {
            "fills": 2816,
            "fills_sha256": "c47bab830bf4068a4e5c1cf88b7aca4571f9b2cff847f10c4d6e1ef0512a6863",
            "total_return": -0.878874,
            "max_drawdown": -0.932318,
            "sharpe": -0.252361,
            "psr": 0.257684,
            "net_pnl": -8788.74,
            "funding": -3993.3,
            "liquidated": False,
            "data_read_sha256": "75751eb9155f0870e38c57b8072adb762c2cd9754c01df67842007cb0041731d",
        },
    ),
    "sma_cross_hyperliquid_1h.toml": (
        ("2026-06-01", "2026-11-01"),
        {
            "fills": 174,
            "fills_sha256": "ba396bc7d80fa24164adf323b4b3aa806897a2a256f0a7e99fd3bb6cd73a2626",
            "total_return": -0.142208,
            "max_drawdown": -0.274325,
            "sharpe": -0.76267,
            "psr": 0.313271,
            "net_pnl": -1422.08,
            "funding": -25.82,
            "liquidated": False,
            "data_read_sha256": "de022cdea6368fd93aa5512d01a50fa92b666a15df8ae7efff17a4ccb97ae38e",
        },
    ),
}


def summary(r: runner.Result) -> dict[str, object]:
    """Resume un run en lo que fija la referencia: el hash de los fills y unas cifras redondeadas.

    El dinero, al céntimo; las proporciones (rentabilidad, drawdown, Sharpe y PSR), a 6
    decimales. Así el redondeo de la última cifra de un float no la rompe en otra máquina.
    """
    fills = r.fills[HASHED].to_csv(index=False, lineterminator="\n")
    computed = metrics.compute(
        r.equity, r.trades, r.funding, r.config.account.capital, r.config.account.leverage,
        r.liquidation,
    )  # fmt: skip
    return {
        "fills": len(r.fills),
        "fills_sha256": hashlib.sha256(fills.encode()).hexdigest(),
        "total_return": round(float(computed["total_return"]), 6),
        "max_drawdown": rounded(computed["max_drawdown"]),
        "sharpe": rounded(computed["sharpe"]),
        "psr": rounded(computed["psr"]),
        "net_pnl": round(float(r.trades.net_pnl.sum()), 2),
        "funding": round(float(r.funding.payment.sum()) if len(r.funding) else 0.0, 2),
        "liquidated": r.liquidation is not None,
        "data_read_sha256": r.data_read_sha256,
    }


def rounded(value: float | None) -> float | None:
    """Redondea una métrica como `total_return`; None se queda (sin Sharpe definido, p. ej.)."""
    return None if value is None else round(value, 6)


@pytest.mark.parametrize("name", list(REFERENCES))
def test_reference_runs_do_not_move(name: str) -> None:
    cfg = config.load(REPO / "configs" / "backtest" / name)
    window, expected = REFERENCES[name]
    bars = CATALOG / "data" / "bar"
    instrument = cfg.data.instrument
    if not any(bars.glob(f"{instrument}-*")):
        pytest.skip(f"sin catálogo local de {instrument}")
    data = dataclasses.replace(cfg.data, catalog=str(CATALOG))
    if window:
        data = dataclasses.replace(data, start=window[0], end=window[1])
    r = runner.run(dataclasses.replace(cfg, data=data))
    assert summary(r) == expected
    fingerprint.check(f"reference|{name}", r)  # y todas sus tablas, celda a celda


def from_disk(run_dir: Path) -> dict[str, object]:
    """Resume un run guardado como `summary`, leyendo lo que escribió en `run_dir`."""
    fills = pd.read_parquet(run_dir / "fills.parquet")
    trades = pd.read_parquet(run_dir / "trades.parquet")
    funding = pd.read_parquet(run_dir / "funding.parquet")
    saved = json.loads((run_dir / "metrics.json").read_text())
    run = json.loads((run_dir / "run.json").read_text())
    csv = fills[HASHED].to_csv(index=False, lineterminator="\n")
    return {
        "fills": len(fills),
        "fills_sha256": hashlib.sha256(csv.encode()).hexdigest(),
        "total_return": round(float(saved["total_return"]), 6),
        "max_drawdown": rounded(saved["max_drawdown"]),
        "sharpe": rounded(saved["sharpe"]),
        "psr": rounded(saved["psr"]),
        "net_pnl": round(float(trades.net_pnl.sum()), 2),
        "funding": round(float(funding.payment.sum()) if len(funding) else 0.0, 2),
        "liquidated": run["liquidation"] is not None,
        "data_read_sha256": run["data_read_sha256"],
    }


def test_the_grid_reference_by_the_command_line(
    tmp_path: Path,
) -> None:
    # `python -m cayiforge.backtest run`, por cli.main (revisor de Cli-1, m-1): __main__.py está
    # fuera del hash, y esto prueba que lo que lanza da la referencia.
    name = "grid_neutral_btcusdt.toml"
    window, expected = REFERENCES[name]
    assert window is None  # la ventana de la config, tal cual
    cfg = config.load(REPO / "configs" / "backtest" / name)
    if not any((CATALOG / "data" / "bar").glob(f"{cfg.data.instrument}-*")):
        pytest.skip(f"sin catálogo local de {cfg.data.instrument}")
    # Como en el proceso nuevo de la línea de comandos: si no, y otro test ya la importó, el
    # registro apuntaría este run como `error`, y `run` saldría con él en vez de con 0.
    as_first_imported(cfg.strategy.path)
    lines = (REPO / "configs" / "backtest" / name).read_text().splitlines()
    at = lines.index("[data]") + 1
    path = tmp_path / name
    path.write_text("\n".join([*lines[:at], f"catalog = {json.dumps(str(CATALOG))}", *lines[at:]]))
    runs = tmp_path / "runs"
    shown = ("display.width", "display.max_columns", "display.max_rows")
    # La CLI las cambia para todo el proceso: el contexto las devuelve al salir.
    with pd.option_context(*[x for key in shown for x in (key, pd.get_option(key))]):
        cli.main(["--runs-dir", str(runs), "run", str(path)])
    (run_dir,) = [d for d in runs.iterdir() if d.is_dir()]
    assert from_disk(run_dir) == expected


def test_the_grid_reference_cut_short_has_the_same_past() -> None:
    # "El pasado no se mueve" (Mejora Continua, run 48, §4), con datos de verdad: el grid de
    # referencia cortado a mitad da, antes de su última barra, los mismos fills y la misma curva
    # que entero, y en su corte el motor está como lo deja el entero (Cayi, Pap-6 = b: la foto).
    # Un look-ahead de más de una barra (algo que lee datos de después) lo rompería; uno de una,
    # solo si su efecto cae en la barra de este corte, y llenar con el cierre de la misma barra, no.
    # La guarda del bot de papel (paper.against) hace lo mismo en cada pasada.
    name = "grid_neutral_btcusdt.toml"
    cfg = config.load(REPO / "configs" / "backtest" / name)
    if not any((CATALOG / "data" / "bar").glob(f"{cfg.data.instrument}-*")):
        pytest.skip(f"sin catálogo local de {cfg.data.instrument}")
    whole = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, catalog=str(CATALOG)))
    cut = dataclasses.replace(whole, data=dataclasses.replace(whole.data, end="2024-09-16"))
    started = pd.Timestamp("2024-10-01", tz="UTC")
    full = runner.simulate(runner.prepare(whole), "whole", started)
    short = runner.simulate(runner.prepare(cut), "cut", started, snapshot=True)
    last = pd.Timestamp(str(short.config.data.end)) - pd.Timedelta(minutes=1)  # su última barra

    def before(r: runner.Result) -> tuple[str, str]:
        fills = r.fills[pd.to_datetime(r.fills.ts_event, utc=True) < last]
        equity = r.equity[pd.to_datetime(r.equity.ts, utc=True) < last]
        return fills[HASHED].to_csv(index=False), equity.to_csv(index=False)

    # Con fills antes del corte, o compararía dos tablas vacías (revisor del papel, m-14).
    assert (pd.to_datetime(short.fills.ts_event, utc=True) < last).sum() > 0
    assert before(short) == before(full)
    assert short.snapshot is not None and short.snapshot.orders
    assert paper.photo_at(full, last) == paper.photo_of(short.snapshot)
