"""Ejecuta un backtest a partir de una RunConfig: entran datos del catálogo, salen DataFrames."""

import dataclasses
import importlib
import math
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from types import ModuleType
from warnings import warn

import numpy as np
import pandas as pd
from nautilus_trader.accounting.error import AccountError
from nautilus_trader.accounting.margin_models import StandardMarginModel
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import USDC
from nautilus_trader.model.data import Bar, BarType, FundingRateUpdate
from nautilus_trader.model.enums import (
    AccountType,
    ContingencyType,
    OmsType,
    OrderSide,
    OrderType,
    TimeInForce,
    TriggerType,
)
from nautilus_trader.model.identifiers import InstrumentId, Venue
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Money, Quantity
from nautilus_trader.model.orders import Order
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from nautilus_trader.trading.strategy import Strategy

from cayiforge.backtest import margin, stops, store, trials
from cayiforge.backtest.config import Data, RunConfig
from cayiforge.backtest.venue import (
    TRIGGER_TYPES,
    FundingPayment,
    HyperliquidModule,
    MarginFillModel,
    sim_instrument,
)
from cayiforge.data.bars import INTERVALS, MissingBars, bar_type

HOUR_NS = 3_600_000_000_000

trials.loaded_simulator_sha256()  # el simulador que este proceso acaba de importar


class MissingData(ValueError):
    """Al run le faltan datos del catálogo en su rango: barras o funding.

    Sin barras de la estrategia, sin las de ejecución que hacen falta o sin funding ni proxy que
    lo cubra. Es un `ValueError`, como los demás fallos de `prepare`, con tipo propio: quien deba
    distinguir "faltan datos" de una config mal puesta, de unos parámetros que la estrategia
    rechaza o de un catálogo roto lo hace por él, no por el texto (la banda de una congelada,
    que solo descarta las primeras ventanas sin datos).

    `before_start` dice si lo que falta es de antes del inicio del run: las barras previas con
    que una estrategia resuelve sus parámetros (el rango de un grid, con sus `range_days`; su
    `MissingBars`). A diferencia de las demás faltas, esa no la arregla esperar: lo que se grabe
    después no la trae, y una incubación puede negarse en cuanto la ve. Es un atributo y no una
    subclase para que el tipo, que apuntan el registro y la banda, siga siendo el mismo.
    """

    before_start: bool = False


@dataclass(frozen=True)
class OpenOrder:
    """Una orden que seguía abierta en la foto de un run (`Snapshot`)."""

    side: str  # "BUY" o "SELL"
    price: float | None  # su precio límite; None en una orden sin precio
    qty: float  # lo que le quedaba por llenar, en BTC, de lo que se envió
    type: str = "LIMIT"  # el de la tabla `orders`: STOP_LIMIT, un stop; LIMIT_IF_TOUCHED, un take
    trigger_price: float | None = None  # a qué precio se dispara; None si no es un stop ni un take
    reduce_only: bool = False


@dataclass(frozen=True)
class OpenPosition:
    """La posición abierta en la foto de un run (`Snapshot`)."""

    side: str  # "LONG" o "SHORT"
    qty: float  # en BTC, sin signo
    avg_px: float  # precio medio de entrada
    # El margen aislado que la respalda, en USDC; 0 en cross, donde la respalda toda la cuenta
    # (`Snapshot.balance`). Con `qty` y `avg_px` es la `margin.Position` de la que parte quien
    # proyecta su liquidación si se llenan las órdenes abiertas (`margin.fill`).
    isolated_margin: float
    liq_price: float | None  # None si ningún precio positivo la liquidaría


@dataclass(frozen=True)
class Snapshot:
    """La foto de un run a su última barra, antes de que la estrategia se pare.

    Lo que un run normal no deja ver: al acabar los datos, `on_stop` cancela las órdenes y cierra
    la posición, y el resultado solo trae lo de después. Con `simulate(..., snapshot=True)` se
    guarda antes lo que seguía vivo, para quien sigue una estrategia que no ha terminado (el bot
    de papel). Tras una liquidación no queda nada abierto: sin posición ni órdenes, con la
    equity que dejó.

    Es la fila de la curva de esa barra tal como estaba antes de parar. En `Result.equity` no
    queda: el cierre de `on_stop` se llena en ese mismo instante y la sustituye por la de
    después (sin posición, con lo que costó cerrarla).
    """

    ts: pd.Timestamp  # el cierre de la última barra o, si liquidó, el instante de la liquidación
    price: float  # el cierre de esa barra o, si liquidó, el precio de la liquidación
    equity: float  # la de la curva en ese instante, en USDC: `balance` más lo no realizado
    balance: float  # el saldo de la cuenta, en USDC: en cross, lo que respalda la posición
    position: OpenPosition | None  # None sin posición
    orders: tuple[OpenOrder, ...]  # por precio, de menor a mayor


@dataclass
class Result:
    """Resultados en bruto de una ejecución, antes de calcular métricas."""

    run_id: str  # el del registro de pruebas y el del directorio del run
    started: pd.Timestamp
    config: RunConfig  # la recibida, con start y end fijados a las barras que se usaron
    equity: pd.DataFrame  # una fila por barra: la cuenta muestreada al cierre
    trades: pd.DataFrame  # una fila por posición, de abrirla a quedar plano
    fills: pd.DataFrame
    funding: pd.DataFrame  # una fila por pago sobre una posición abierta
    liquidation: dict | None
    data: list[dict]  # huella de cada archivo del catálogo leído (store.fingerprint)
    data_read_sha256: str  # huella de lo que se leyó de ellos (la función data_read_sha256)
    extra_metrics: dict  # métricas que no salen de la curva ni de las operaciones
    tables: dict[str, pd.DataFrame]  # tablas adicionales: órdenes y las propias de la estrategia
    # Lo que hay que tener presente al leer los resultados: {"code", "text"}, con el código de
    # metric_help.WARNINGS y el texto en inglés.
    warnings: list[dict[str, str]]
    registry: str | None = None  # el registro de pruebas donde quedó apuntado (run)
    run_dir: Path | None = None  # donde quedó guardado (run, con `keep`)
    snapshot: Snapshot | None = None  # la foto a la última barra, si se pidió (simulate)


def run(
    cfg: RunConfig,
    run_id: str | None = None,
    sweep_id: str | None = None,
    source: Path | None = None,
    keep: Callable[[Result], Path] | None = None,
) -> Result:
    """Ejecuta el backtest de `cfg` y lo apunta en el registro de pruebas (trials.py).

    Apunta el lanzamiento antes de empezar y, al acabar, el resultado; si falla, el error (o
    `aborted`, con Ctrl-C) antes de dejar pasar la excepción. Así cuenta cualquier backtest. El
    fallo lleva su fase: `prepare` (la config, los datos o unos parámetros que la estrategia
    rechaza), `simulate` o `save` (`keep`); desde `simulate`, también la `trial_key` y los días
    que corrió (`trials.window`), para saber si se repitió (freeze, Err-2 y Err-w1).

    :param run_id: el del run; por defecto, uno nuevo (`trials.new_id`).
    :param sweep_id: el del barrido que lo lanza, si lo hay.
    :param source: el archivo del que salió `cfg`, si lo hay (un TOML o el config.json de un run).
    :param keep: guarda el run y devuelve su directorio (sweep.execute). Va antes de apuntar el
        resultado: el registro nunca da por bueno un run que no llegó a guardarse; si falla, queda
        el error. Sin él (los tests, un script suelto), el resultado se apunta sin run guardado:
        cuenta en M igual, pero no se puede abrir. Para guardarlo, `sweep.execute`.
    :raises ValueError: si no hay barras en el rango pedido, o faltan barras de ejecución.
    :raises NotImplementedError: si la estrategia envió órdenes que el simulador no modela.
    """
    started = pd.Timestamp.now(tz="UTC")
    run_id = run_id or trials.new_id(cfg.name, started)
    launch = trials.record_launch(cfg, run_id, sweep_id, source)
    phase, key, ran = trials.PREPARE, None, None
    try:
        prepared = prepare(cfg)
        phase, ran = "simulate", prepared.used
        if launch["strategy_sha256"] is not None:
            key = trials.trial_key(prepared.resolved, launch["strategy_sha256"])
        result = simulate(prepared, run_id, started)
        result = dataclasses.replace(result, registry=str(trials.location()))
        if keep:
            phase = "save"
            result = dataclasses.replace(result, run_dir=keep(result))
    except KeyboardInterrupt as exc:
        trials.record_failure(run_id, "aborted", exc, phase, key, ran)
        raise
    except Exception as exc:
        trials.record_failure(run_id, "error", exc, phase, key, ran)
        raise
    trials.record_result(result, launch["strategy_sha256"])
    return result


@dataclass(frozen=True)
class GapFill:
    """Con qué se ejecutaron, en el modo de incubación, los minutos sin barra de ejecución.

    Lo decide `gap_cover` y lo arma `fill_gaps`. Las cuentas son sobre los minutos que cierran
    después de la primera barra de la estrategia y hasta la última.
    """

    # Los tipos de barra de más que se leyeron para ello, los de la escalera (`fill_gaps`):
    # van en la huella de los datos. Ninguno si no falta ninguna barra de ejecución.
    types: tuple[BarType, ...] = ()
    # Minutos que ejecutó una vela más gruesa, por su intervalo ("15m": 30).
    coarse: dict[str, int] = dataclasses.field(default_factory=dict)
    # Lo que dura cada una de esas velas, en minutos de reloj, por su cierre.
    candles: dict[int, int] = dataclasses.field(default_factory=dict)
    flat: int = 0  # cierres de la estrategia ejecutados con una barra plana a su cierre
    unexecuted: int = 0  # minutos sin barra de ejecución que no ejecutó nada


@dataclass(frozen=True)
class Prepared:
    """Lo que el run necesita antes de simular: la config resuelta y los datos ya leídos."""

    cfg: RunConfig  # con los parámetros que resolvió la estrategia
    used: Data  # la sección `data` con start y end fijados a las barras que se usan
    catalog: ParquetDataCatalog
    data_instrument: Instrument  # el del catálogo
    instrument: Instrument  # el que se simula, con la economía de Hyperliquid (sim_instrument)
    btype: BarType  # las barras de la estrategia
    exec_type: BarType  # las de ejecución
    bars: list[Bar]
    exec_bars: list[Bar]
    unwatched: float  # minutos sin barra de ejecución (`unwatched_minutes`)
    funding: list[FundingPayment]
    strategy: Strategy  # ya construida, sin registrar: sirve para un solo `simulate`
    grid_warnings: list[dict[str, str]]  # los avisos del grid lleno (`full_grid_warnings`)
    # Solo en el modo de incubación (`prepare`), que el resultado lleva marcado: con qué se
    # ejecutaron los minutos sin barra de ejecución. None en un backtest.
    gap_fill: GapFill | None

    @property
    def resolved(self) -> RunConfig:
        """La config que repite el run: la resuelta, con el rango fijado."""
        return dataclasses.replace(self.cfg, data=self.used)


def prepare(cfg: RunConfig, incubation: bool = False) -> Prepared:
    """Resuelve la config, lee los datos y construye la estrategia: lo que falla antes de simular.

    Un fallo aquí es de la config, de los datos o de unos parámetros que la estrategia rechaza al
    construirse (como en `validate`), no del simulador (fase `prepare` del registro). También el
    aviso del grid lleno se calcula aquí: si fallara tras simular, dejaría como `error` un run ya
    simulado.

    :param incubation: el modo de incubación (docs/backtest.md, "Incubación"): no se niega por las
        barras de ejecución que falten, ni por el tope `max_unwatched_share` ni por una barra de
        la estrategia sin ninguna dentro, y se simula hasta el final: los minutos que faltan se
        ejecutan con la vela más fina que quepa entera en el hueco o, en los cierres de la
        estrategia que ninguna cubre, con una barra plana a su cierre (`fill_gaps`). Si los
        huecos dejan la incubación sin veredicto lo decide la regla sellada en la congelada
        (`gaps`), que se cuenta aparte. `run` nunca lo usa: un backtest no se apunta así. Solo
        se pide aquí: ningún valor de la config lo activa.
    :raises MissingData: si faltan datos: no hay barras en el rango pedido, faltan barras de
        ejecución (nunca en el modo de incubación), no hay funding que lo cubra o faltan las
        barras previas con que la estrategia resuelve sus parámetros (`resolve_strategy`).
    :raises ValueError: además, si la estrategia rechaza sus parámetros o `max_unwatched_share`
        no es un número finito.
    """
    share = cfg.data.max_unwatched_share
    # Un config.json admite `null`, y un TOML, `nan` o `true`: con ellos el tope no compararía
    # nada (o rompería a mitad), así que no se pasa de aquí. También en el modo de incubación.
    if isinstance(share, bool) or not isinstance(share, int | float) or not math.isfinite(share):
        raise ValueError(f"data.max_unwatched_share must be a finite number, not {share!r}")
    catalog = ParquetDataCatalog(cfg.data.catalog)
    cfg = resolve_strategy(cfg, catalog)
    (data_instrument,) = catalog.instruments(instrument_ids=[cfg.data.instrument])
    instrument = sim_instrument(data_instrument, cfg)
    btype = bar_type(instrument, INTERVALS[cfg.data.bar])
    strat = strategy(cfg, instrument.id, btype)  # antes de leer barras: si la rechaza, ya
    grid_warnings = full_grid_warnings(cfg)
    bars = strategy_bars(catalog, cfg, btype, instrument)
    exec_type = bar_type(instrument, INTERVALS[cfg.data.execution_bar])
    if INTERVALS[cfg.data.execution_bar].delta > INTERVALS[cfg.data.bar].delta:
        raise ValueError("execution bars cannot be longer than the strategy bars")
    exec_bars, unwatched, gap_fill = execution_bars(
        catalog,
        exec_type,
        btype,
        bars,
        instrument,
        share,
        incubation,
    )
    funding = funding_schedule(catalog, cfg, bars[0].ts_init, bars[-1].ts_init)
    # Se fija el rango para que la config guardada repita esta ejecución aunque el catálogo crezca.
    first, last = (pd.Timestamp(b.ts_init, tz="UTC") for b in (bars[0], bars[-1]))
    used = dataclasses.replace(
        cfg.data,
        start=first.isoformat(),
        end=(last + INTERVALS[cfg.data.bar].delta).isoformat(),
    )
    return Prepared(
        cfg=cfg,
        used=used,
        catalog=catalog,
        data_instrument=data_instrument,
        instrument=instrument,
        btype=btype,
        exec_type=exec_type,
        bars=bars,
        exec_bars=exec_bars,
        unwatched=unwatched,
        funding=funding,
        strategy=strat,
        grid_warnings=grid_warnings,
        gap_fill=gap_fill,
    )


def simulate(
    prepared: Prepared, run_id: str, started: pd.Timestamp, snapshot: bool = False
) -> Result:
    """Ejecuta el backtest preparado en Nautilus, con el módulo que simula Hyperliquid.

    :param snapshot: guarda además la foto del run a su última barra, antes de que la estrategia
        se pare: las órdenes abiertas, la posición y la equity (`Snapshot`, en
        `Result.snapshot`). El resto del resultado es el mismo que sin ella. `run` nunca la pide.
    """
    cfg, catalog, instrument = prepared.cfg, prepared.catalog, prepared.instrument
    btype, exec_type, bars = prepared.btype, prepared.exec_type, prepared.bars
    lasts = prepared.gap_fill.candles if prepared.gap_fill else None
    module = HyperliquidModule(instrument, cfg, prepared.funding, exec_type, btype, lasts)
    engine = build_engine(cfg, instrument, module)
    try:  # el motor reserva recursos nativos: se liberan también si algo falla
        if prepared.exec_bars:  # antes: a igual instante, Nautilus respeta el orden de entrada
            engine.add_data(prepared.exec_bars)
        engine.add_data(bars)
        strat = prepared.strategy
        engine.add_strategy(strat)
        try:
            photo = run_engine(engine, module, bars[-1].ts_init if snapshot else None)
            module.end_instant(sys.maxsize)  # el último, que nada cierra
            if module.q:
                module.note_unprotected(module.q, None)
        except Exception:
            # Con una orden que el simulador no modela, lo que hay que decir es eso: una límite
            # con caducidad, p. ej., hace fallar antes el invariante de la barra (`check_way`).
            supported_orders_only(engine)
            raise
        supported_orders_only(engine)
        # Lo que el modo de incubación leyó de más para ejecutar sus huecos: va en la huella.
        gap_types = prepared.gap_fill.types if prepared.gap_fill else ()

        result = Result(
            run_id=run_id,
            started=started,
            config=prepared.resolved,
            equity=frame(module.equity_rows),
            trades=trades(engine, module, cfg.account.capital),
            fills=fills(engine, module),
            funding=frame(module.funding_rows, FUNDING_COLUMNS),
            liquidation=module.liquidation,
            data=[
                store.fingerprint(f) for f in data_files(catalog, cfg, btype, exec_type, gap_types)
            ],
            data_read_sha256=data_read_sha256(
                catalog,
                cfg,
                {btype, exec_type, *gap_types},
                prepared.data_instrument,
                bars[0].ts_init,
                bars[-1].ts_init,
            ),
            extra_metrics={
                "execution_bar": cfg.data.execution_bar,
                "coarse_execution": cfg.data.execution_bar != "1m",
                "unwatched_minutes": prepared.unwatched,
                "limits_skipped": len(module.skipped_limits),
                "orders_margin_rejected": module.margin_episodes,
                "orders_margin_canceled": len(module.margin_canceled),
                **incubation_metrics(prepared.gap_fill),
                **module.tally.metrics(),
                **module.turns.metrics(),
                **(strat.report_metrics() if hasattr(strat, "report_metrics") else {}),
            },
            tables={
                "orders": orders(
                    engine, module.after_liquidation, module.margin_rejected, module.margin_canceled
                ),
                **(strat.report_tables() if hasattr(strat, "report_tables") else {}),
            },
            warnings=prepared.grid_warnings
            + warnings(
                cfg,
                engine,
                len(module.skipped_limits),
                module.margin_episodes,
                len(module.margin_canceled),
            )
            + gap_warnings(prepared.gap_fill, cfg.data.execution_bar)
            + stop_warnings(module.tally.metrics(), cfg.data.execution_bar)
            + turn_warnings(module.turns.metrics(), module.liquidation is not None),
            snapshot=photo,
        )
    finally:
        engine.dispose()
    check_cost_totals(result.trades, result.fills)
    return result


def run_engine(
    engine: BacktestEngine, module: HyperliquidModule, snapshot_ns: int | None
) -> Snapshot | None:
    """Corre el motor hasta el final de los datos; con `snapshot_ns`, saca antes la foto del run.

    Sin ella, `engine.run()` de siempre. Con ella, en modo streaming: Nautilus procesa todos los
    datos y no para a la estrategia, así que las órdenes y la posición siguen vivas para la foto;
    después `engine.end()` la para (`on_stop`) y cierra el run como uno normal, pase lo que pase
    con la foto. En ese modo, la parada por liquidación (el `AccountError` de
    `HyperliquidModule.liquidate`) no se queda dentro del motor: sale, y aquí se recoge, como
    hace él sin streaming. La liquidación ya está apuntada en el módulo.

    La foto la saca el módulo cada vez que acaba de procesar algo tras la última barra, y vale la
    última: así lleva lo que hacen las alarmas del reloj que suenan justo a su cierre, que Nautilus
    reparte después. No al volver de `run`: antes, Nautilus vacía las órdenes pendientes en el mismo
    instante, y las que responden a un stop que saltó nada más enviarlo a ese cierre no llegarían
    hasta la barra siguiente si el run siguiera. Si queda alguna en camino, la foto no pasa de ahí:
    el vaciado se reconoce porque el motor ya ha contado todos los datos
    (`BacktestEngine.iteration`). Es la misma que da un run más largo (`paper.photo_at`). Tras una
    liquidación no hubo última barra: se saca al volver.

    :param snapshot_ns: el cierre (`ts_init`) de la última barra de la estrategia; None, sin foto.
    :raises RuntimeError: si el run no pasó por esa barra y tampoco se liquidó.
    """
    if snapshot_ns is None:
        engine.run()
        return None
    taken: list[Snapshot] = []
    total, waiting = len(engine.data), False

    def photo() -> None:
        nonlocal waiting
        if engine.iteration < total or not waiting:
            taken.append(take_snapshot(engine, module))
            waiting = bool(engine.cache.orders_inflight(instrument_id=module.instrument.id))

    module.last_close = (snapshot_ns, photo)
    try:
        try:
            engine.run(streaming=True)
        except AccountError:
            pass
        if not taken and not module.liquidation:
            raise RuntimeError("the run did not go through its last bar: no snapshot")
        return taken[-1] if taken else take_snapshot(engine, module)
    finally:
        module.last_close = None
        engine.end()


def take_snapshot(engine: BacktestEngine, module: HyperliquidModule) -> Snapshot:
    """Saca la foto del run tal como está el motor: la última fila de la curva y lo abierto.

    El precio, la equity, el saldo, la posición, su margen aislado y su precio de liquidación,
    de la última fila de la curva del módulo (el cierre de la última barra); las órdenes
    abiertas, del motor, por lo que les queda por llenar, y con ellas las enviadas que aún no han
    llegado al exchange. Tras una liquidación, la fila que dejó y nada abierto: lo que el motor crea
    tener ya no existe.

    :raises RuntimeError: si la curva no tiene ninguna fila.
    """
    if not module.equity_rows:
        raise RuntimeError("no equity row to take the snapshot from")
    row = module.equity_rows[-1]
    ts = pd.Timestamp(row["ts"], tz="UTC")
    price, equity, balance = row["price"], row["equity"], row["balance"]
    if module.liquidation:
        return Snapshot(ts, price, equity, balance, None, ())
    q, liq_price = row["position"], row["liq_price"]
    position = (
        OpenPosition(
            side="LONG" if q > 0 else "SHORT",
            qty=abs(q),
            avg_px=row["avg_px"],
            isolated_margin=row["isolated_margin"],
            liq_price=None if math.isnan(liq_price) else liq_price,
        )
        if q
        else None
    )
    iid = module.instrument.id
    # Una que espera a cancelarse sale en las dos listas.
    alive = {
        order.client_order_id: order
        for order in [
            *engine.cache.orders_open(instrument_id=iid),
            *engine.cache.orders_inflight(instrument_id=iid),
        ]
    }
    open_orders = [
        OpenOrder(
            side=order.side.name,
            price=order.price.as_double() if order.has_price else None,
            qty=order.leaves_qty.as_double(),
            type=order.order_type.name,
            trigger_price=order.trigger_price.as_double() if order.has_trigger_price else None,
            reduce_only=order.is_reduce_only,
        )
        for order in alive.values()
    ]
    by_price = sorted(open_orders, key=lambda o: (o.price is None, o.price or 0.0, o.side))
    return Snapshot(ts, price, equity, balance, position, tuple(by_price))


def validate(cfg: RunConfig) -> None:
    """Comprueba sin ejecutarla que la estrategia acepta sus parámetros.

    Construye su config y la propia estrategia, que puede rechazarlos (p. ej., una media rápida
    más lenta que la lenta). Lee el catálogo solo si la estrategia completa sus parámetros con él.
    Avisa, sin fallar, si una rejilla se liquidaría con un lado lleno antes de llegar a su stop
    (`full_grid_warnings`): aquí no gasta ninguna prueba del registro.
    """
    cfg = resolve_strategy(cfg, ParquetDataCatalog(cfg.data.catalog))
    btype = bar_type(cfg.data.instrument, INTERVALS[cfg.data.bar])
    strategy(cfg, InstrumentId.from_str(cfg.data.instrument), btype)
    for found in full_grid_warnings(cfg):
        warn(f"{cfg.name}: {found['text']}", stacklevel=2)


def full_grid_warnings(cfg: RunConfig) -> list[dict[str, str]]:
    """Avisa si una rejilla, con un lado entero lleno, se liquidaría antes de llegar a su stop.

    La "liquidación con el grid lleno" que Binance y OKX enseñan antes de arrancar un grid
    (Auditoría, Au-5b). Para las estrategias cuyo módulo define `levels_prices` y `level_qty`
    (hoy, GridNeutral; el contrato entero, en su `resolve_params`), con los parámetros ya
    resueltos. Llena todas las compras (del nivel de debajo del más alto al más bajo) o todas las
    ventas (`full_side_liquidation`, sin costes ni funding) y compara el precio de liquidación con
    el cierre al que pararía el stop. Es una cota, y el texto lo dice ("at most"): llena `levels`
    − 1 niveles de un lado, como si el precio hubiera arrancado en el otro extremo, y una rejilla
    que arranca dentro de su rango tiene menos de ese lado. Es un aviso y no un error: las demos
    liquidan a propósito. El stop mira el cierre de cada vela, así que una liquidación más allá
    de él tampoco está descartada: una vela puede saltárselo.
    """
    module, cls_name = strategy_module(cfg)
    if not (hasattr(module, "levels_prices") and hasattr(module, "level_qty")):
        return []
    c = getattr(module, cls_name + "Config")(
        instrument_id=InstrumentId.from_str(cfg.data.instrument),
        bar_type=bar_type(cfg.data.instrument, INTERVALS[cfg.data.bar]),
        **cfg.strategy.params,
    )
    prices = module.levels_prices(c.lower, c.upper, c.levels)
    sizing = {"lower": c.lower, "upper": c.upper, "budget": c.budget, "leverage": c.leverage,
              "levels": c.levels}  # fmt: skip
    qty = float(module.level_qty(sizing, Decimal(cfg.rules.size_increment)))
    reach = c.stop_k * (c.upper - c.lower) / (c.levels - 1)
    out = []
    for side, levels, stop in (
        ("buy", prices[-2::-1], c.lower - reach),
        ("sell", prices[1:], c.upper + reach),
    ):
        sign = 1 if side == "buy" else -1
        liquidation = full_side_liquidation(cfg, levels, sign * qty)
        if liquidation > 0 and sign * (liquidation - stop) >= 0:
            out.append(
                warning(
                    "grid_liquidation_before_stop",
                    f"with every {side} of the grid filled (at most: {len(levels)} levels) it "
                    f"would be liquidated at about {liquidation:,.0f}, before its stop at "
                    f"{stop:,.0f}",
                )
            )
    return out


def full_side_liquidation(cfg: RunConfig, prices: Sequence[float], qty: float) -> float:
    """Calcula el precio de liquidación tras llenarse una orden de `qty` (con signo) en cada precio.

    Con las reglas del simulador (`margin.filled`) y sin costes ni funding: en isolated respalda la
    posición el margen inicial de cada nivel; en cross, el capital de la cuenta.
    """
    account = cfg.account
    full = margin.filled(prices, qty, account.leverage, account.isolated_margin)
    isolated = account.margin_mode == "isolated"
    collateral = full.isolated_margin if isolated else account.capital
    return margin.margin_call_price(collateral, full.qty, full.avg_px, cfg.rules.maintenance_margin)


def strategy_bars(
    catalog: ParquetDataCatalog, cfg: RunConfig, btype: BarType, instrument: Instrument
) -> list[Bar]:
    """Lee las barras de la estrategia en [start, end), listas para el motor.

    :raises MissingData: si no hay ninguna en ese rango.
    """
    start, end = timestamp(cfg.data.start), timestamp(cfg.data.end)
    bars = catalog.bars(bar_types=[str(btype)], start=start, end=end)
    bars = [b for b in bars if end is None or b.ts_init < end.value]
    if not bars:
        raise MissingData(f"no {btype} bars between {start} and {end}")
    return with_size_precision(bars, instrument)


def build_engine(
    cfg: RunConfig, instrument: Instrument, module: HyperliquidModule
) -> BacktestEngine:
    """Crea el motor de Nautilus con el exchange simulado de Hyperliquid y el instrumento."""
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggingConfig(log_level="ERROR"), run_analysis=False)
    )
    engine.add_venue(
        venue=Venue(instrument.id.venue.value),
        oms_type=OmsType.NETTING,  # una posición por instrumento, como en Hyperliquid
        account_type=AccountType.MARGIN,
        base_currency=USDC,
        starting_balances=[Money(cfg.account.capital, USDC)],
        default_leverage=Decimal(str(cfg.account.leverage)),
        margin_model=StandardMarginModel(),
        fill_model=MarginFillModel(module),
        modules=[module],
        # Cada barra, en apertura, máximo, mínimo y cierre: el camino "subió primero" que el
        # módulo supone del motor (`venue.walk`). Es el valor por defecto; aquí, a la vista.
        bar_adaptive_high_low_ordering=False,
    )
    engine.add_instrument(instrument)
    # Nautilus 1.231 no comprueba el margen: el módulo se pone delante de su control de riesgo.
    module.guard_orders(engine.kernel.risk_engine)
    return engine


FUNDING_COLUMNS = ["ts", "rate", "hours", "proxy", "position", "price", "payment"]


def frame(rows: list[dict], columns: list[str] | None = None) -> pd.DataFrame:
    """Pasa filas del módulo a un DataFrame, con `ts` como fecha UTC."""
    df = pd.DataFrame(rows, columns=columns)
    df["ts"] = pd.to_datetime(df.ts.astype("int64"), utc=True)
    return df


def fills(engine: BacktestEngine, module: HyperliquidModule) -> pd.DataFrame:
    """Devuelve los fills que vio el simulador, con el dinero en números y su deslizamiento.

    Solo los que anotó el módulo (`fill_rows`, por su `trade_id`) y, si hubo liquidación, ella al
    final: lo que el motor llene después (el cierre de la estrategia al pararse, que no sabe que
    la posición ya no existe) no ocurrió. `seq` es el orden en que el módulo vio cada fill, y la
    liquidación va la última. Las filas van por instante y, en el mismo, por `seq`.

    :raises RuntimeError: si descarta un fill de una orden que el motor no llenó tras la
        liquidación: el módulo no lo vio (Nautilus dejó de publicarlo), y el run no sería fiel.
    """
    f = engine.trader.generate_fills_report().reset_index()
    if f.empty:
        return f
    seen = {r["trade_id"]: (i, r["slippage"]) for i, r in enumerate(module.fill_rows)}
    trade_ids = f.trade_id.astype(str)
    dropped = f.client_order_id.astype(str)[~trade_ids.isin(seen)]
    if unseen := sorted(set(dropped) - module.after_liquidation):
        raise RuntimeError(f"fills the simulator did not see, from orders {unseen}")
    f = f[trade_ids.isin(seen)]
    trade_ids = trade_ids[f.index]
    f = f[["ts_event", "client_order_id", "order_side", "order_type", "liquidity_side"]].assign(
        quantity=f.last_qty.astype(float),
        price=f.last_px.astype(float),
        commission=f.commission.map(money),
        slippage=trade_ids.map(lambda t: seen[t][1]).astype(float),
        seq=trade_ids.map(lambda t: seen[t][0]).astype("int64"),
    )
    if liq := module.liquidation:
        closing = {
            "ts_event": pd.Timestamp(liq["ts"], tz="UTC"),
            "client_order_id": "LIQUIDATION",
            "order_side": "SELL" if liq["position"] > 0 else "BUY",
            "order_type": "LIQUIDATION",
            "liquidity_side": "TAKER",
            "quantity": abs(liq["position"]),
            "price": liq["price"],
            "commission": liq["fee"],
            "slippage": liq["slippage"],
            "seq": len(module.fill_rows),
        }
        f = pd.concat([f, pd.DataFrame([closing])])
    return f.sort_values(["ts_event", "seq"], ignore_index=True)


def timestamp(s: str | None) -> pd.Timestamp | None:
    """Pasa una fecha ISO de la config a Timestamp en UTC; sin zona horaria, se toma como UTC."""
    if s is None:
        return None
    t = pd.Timestamp(s)
    return t.tz_localize("UTC") if t.tz is None else t.tz_convert("UTC")


HIGH_LEVERAGE = 5  # desde aquí, vigilar la liquidación en barras gruesas merece aviso


def warnings(
    cfg: RunConfig,
    engine: BacktestEngine,
    skipped: int,
    margin_rejected: int,
    margin_canceled: int = 0,
) -> list[dict[str, str]]:
    """Lista los avisos sobre el margen y la precisión de la ejecución, cada uno con su código.

    :param skipped: las límites que una barra atravesó sin llenarlas (`limits_skipped`).
    :param margin_rejected: las veces que se rechazaron órdenes por margen
        (`orders_margin_rejected`).
    :param margin_canceled: las límites canceladas, enteras o su resto, por margen al ir a
        llenarse (`orders_margin_canceled`).
    """
    out = []
    if margin_rejected:
        times = "once" if margin_rejected == 1 else f"{margin_rejected} times"
        out.append(
            warning(
                "orders_margin_rejected",
                f"orders rejected for insufficient margin {times}: they did not fit in the free "
                "margin of the account, and Hyperliquid would not have accepted them",
            )
        )
    if margin_canceled:
        orders = "limit order" if margin_canceled == 1 else "limit orders"
        out.append(
            warning(
                "orders_margin_canceled",
                f"{margin_canceled} {orders} no longer fit in the margin when they went to fill: "
                "filled in what fit and the rest canceled, as Hyperliquid does (marginCanceled)",
            )
        )
    if skipped:
        orders = "limit order" if skipped == 1 else "limit orders"
        out.append(
            warning(
                "limits_skipped",
                f"{skipped} {orders} crossed by a bar and left unfilled by the simulator; "
                "Hyperliquid would have filled them",
            )
        )
    exec_bar = cfg.data.execution_bar
    if exec_bar == "1m":
        return out
    out.append(
        warning(
            "coarse_execution",
            f"executed on {exec_bar} bars, not 1m: fills, funding and liquidation are seen at "
            "that resolution",
        )
    )
    if exec_bar == cfg.data.bar:
        # Una IOC se llena al cierre o se cancela: no espera dentro de ninguna barra.
        if any(
            o.order_type == OrderType.LIMIT and o.time_in_force != TimeInForce.IOC
            for o in engine.cache.orders()
        ):
            out.append(
                warning(
                    "limits_on_strategy_bars",
                    f"limit orders filled on the same {exec_bar} bars the strategy decides on; "
                    "use execution_bar = '1m'",
                )
            )
        if cfg.account.leverage >= HIGH_LEVERAGE:
            out.append(
                warning(
                    "high_leverage_coarse",
                    f"{cfg.account.leverage:g}x leverage with liquidation watched on {exec_bar} "
                    "bars; use execution_bar = '1m'",
                )
            )
    return out


def warning(code: str, text: str) -> dict[str, str]:
    """Construye un aviso; su código tiene que estar en metric_help.WARNINGS."""
    return {"code": code, "text": text}


def execution_bars(
    catalog: ParquetDataCatalog,
    exec_type: BarType,
    btype: BarType,
    bars: list[Bar],
    instrument: Instrument,
    max_unwatched: float,
    incubation: bool = False,
) -> tuple[list[Bar], float, GapFill | None]:
    """Lee las barras de ejecución que caen dentro de las de la estrategia.

    Desde el cierre de la primera barra de la estrategia (antes no hay posición) hasta el de la
    última. Ninguna si son del mismo intervalo.

    :param max_unwatched: la fracción de las de ejecución que puede faltar.
    :param incubation: el modo de incubación (`prepare`): no se niega por las que falten ni mira
        `max_unwatched`, y a las que hay añade las que ejecutan los huecos (`fill_gaps`).
    :returns: las barras; los minutos que faltan dentro de las de la estrategia (sin su barra de
        ejecución: en un backtest, sin vigilancia de liquidación ni fills); y, en el modo de
        incubación, con qué se ejecutaron (None en un backtest).
    :raises MissingData: si alguna barra de la estrategia no tiene ninguna de ejecución dentro, o
        si los minutos que faltan superan la fracción `max_unwatched` del total. Nunca en el
        modo de incubación.
    """
    if exec_type == btype:
        return [], 0.0, GapFill() if incubation else None
    first, last = bars[0].ts_init, bars[-1].ts_init
    start, end = (pd.Timestamp(t, tz="UTC") for t in (first, last))
    found = catalog.bars(bar_types=[str(exec_type)], start=start, end=end)
    found = [b for b in found if first <= b.ts_init <= last]
    exec_ns = pd.Timedelta(exec_type.spec.timedelta).value
    c = coverage(
        np.array([b.ts_init for b in bars], dtype="int64"),
        np.array([b.ts_init for b in found], dtype="int64"),
        pd.Timedelta(btype.spec.timedelta).value,
        exec_ns,
    )
    if incubation:
        filled, gap_fill = fill_gaps(catalog, exec_type, btype, bars, found, instrument)
        return filled, c.missing * exec_ns / 60e9, gap_fill
    if c.without:
        raise MissingData(
            f"{c.without} {btype} bars without {exec_type} execution bars inside "
            f"(between {start} and {end}); ingest those bars or use another execution_bar"
        )
    if c.missing > max_unwatched * c.expected:
        raise MissingData(
            f"{c.missing:.0f} of {c.expected} {exec_type} bars missing inside the strategy "
            f"bars, more than the {max_unwatched:.1%} allowed (max_unwatched_share)"
        )
    return with_size_precision(found, instrument), c.missing * exec_ns / 60e9, None


def fill_gaps(
    catalog: ParquetDataCatalog,
    exec_type: BarType,
    btype: BarType,
    bars: list[Bar],
    found: list[Bar],
    instrument: Instrument,
) -> tuple[list[Bar], GapFill]:
    """Añade a las barras de ejecución las que ejecutan sus huecos, en el modo de incubación.

    Cayi, Inc-4 = C e Inc-5 = a (2026-12-04); la regla, en `gap_cover` y en docs/backtest.md
    ("Incubación"). La escalera son los intervalos más gruesos que el de ejecución y hasta el de
    la estrategia: sus velas se leen del catálogo, entre la primera barra de la estrategia y la
    última, solo si falta alguna de ejecución (sin huecos, el run lee lo que un backtest). Un
    intervalo sin velas en el catálogo no aporta ninguna, y no es un error.

    Cada vela elegida entra como una barra más del tipo de las de ejecución, con sus valores:
    el motor de matching y el módulo la tratan como a cualquier otra, y Nautilus 1.231 no
    comprueba que dure lo que dice su tipo (docs/nautilus-2.md). Dentro de ella se supone lo
    mismo que en cualquier barra: si atraviesa límites, de sus dos caminos posibles (subió
    primero o bajó primero) vale el que deja menos equity (`venue.worse_way`), y una
    liquidación llena antes las límites que el precio cruzó por él; si la vela llegó al precio
    del backstop, es de backstop, aunque con las barras de ejecución que faltan quizá no lo
    fuera. Lo que eso no cubre, en docs/backtest.md, "Lo que no cubre". Cuanto más fina la
    vela, menos se supone. La plana de un cierre de la estrategia sin su barra de ejecución
    lleva el cierre de la barra de la estrategia en sus cuatro precios, y el volumen de
    `flat_volume`.

    :param bars: las de la estrategia; `found`, las de ejecución que hay entre la primera y la
        última.
    :returns: las de ejecución con las añadidas, por instante (nunca dos en el mismo), y con qué
        se ejecutó cada hueco, con los tipos de barra que se leyeron para ello.
    :raises ValueError: si falta alguna de ejecución y una vela, de ejecución o de la escalera,
        no cierra en un múltiplo de su intervalo: la regla cuenta con que van alineadas, y con
        una torcida dos velas se pisarían (el mismo precio, visto dos veces).
    """
    exec_ns, strategy_ns = (pd.Timedelta(t.spec.timedelta).value for t in (exec_type, btype))
    strategy_ts = np.array([b.ts_init for b in bars], dtype="int64")
    exec_ts = np.array([b.ts_init for b in found], dtype="int64")
    found = with_size_precision(found, instrument) if found else []
    missing = gap_cover(strategy_ts, exec_ts, [], exec_ns)  # sin escalera: lo que falta
    if not (missing.flat or missing.unexecuted):
        return found, GapFill()
    ladder = [i for i in INTERVALS.values() if exec_ns < i.delta.value <= strategy_ns]
    types = [bar_type(instrument, i) for i in ladder]
    first, last = bars[0].ts_init, bars[-1].ts_init
    start, end = (pd.Timestamp(t, tz="UTC") for t in (first, last))
    candles = [
        # De la estrategia, las ya leídas; la primera nunca cabe: su interior es de antes.
        bars[1:] if t == btype else catalog.bars(bar_types=[str(t)], start=start, end=end)
        for t in types
    ]
    closes = [np.array([b.ts_init for b in step], dtype="int64") for step in candles]
    durations = [i.delta.value for i in ladder]
    for t, ns, ts in [(exec_type, exec_ns, exec_ts), *zip(types, durations, closes, strict=True)]:
        askew = ts[ts % ns != 0]
        if len(askew):
            raise ValueError(
                f"{len(askew)} {t} bars do not close on a multiple of their interval (the first "
                f"at {pd.Timestamp(askew[0], tz='UTC')}): the gaps cannot be executed on candles "
                "that may overlap"
            )
    cover = gap_cover(strategy_ts, exec_ts, list(zip(durations, closes, strict=True)), exec_ns)
    share = Fraction(exec_ns, strategy_ns)
    rows = [
        (b.open, b.high, b.low, b.close, b.volume, b.ts_init)
        for b in (candles[step][i] for step, i in cover.candles)
    ] + [
        (b.close, b.close, b.close, b.close, flat_volume(b.volume, share, instrument), b.ts_init)
        for b in map(bars.__getitem__, cover.flat)
    ]
    if rows:
        *ohlcv, ts = zip(*rows, strict=True)
        made = Bar.from_raw_arrays_to_list(
            exec_type,
            bars[0].open.precision,
            instrument.size_precision,
            *(np.array([x.as_double() for x in column]) for column in ohlcv),
            np.array(ts, dtype="uint64"),
            np.array(ts, dtype="uint64"),
        )
        found = sorted([*found, *made], key=lambda b: b.ts_init)
    coarse: dict[str, int] = {}
    for step, _ in cover.candles:
        name = ladder[step].name
        coarse[name] = coarse.get(name, 0) + durations[step] // exec_ns
    read = tuple(t for t in types if t != btype)
    minute = pd.Timedelta("1min").value
    lasts = {candles[step][i].ts_init: durations[step] // minute for step, i in cover.candles}
    return found, GapFill(read, coarse, lasts, len(cover.flat), cover.unexecuted)


def flat_volume(volume: Quantity, share: Fraction, instrument: Instrument) -> Quantity:
    """Devuelve el volumen de una barra plana: el medio por barra de ejecución.

    El de la barra de la estrategia repartido entre sus barras de ejecución, hacia abajo a lotes
    enteros y nunca menos de uno. El motor ofrece a una orden a mercado un cuarto del volumen de
    la barra y llena el resto un tick peor: con el de la barra de la estrategia entera, la plana
    ofrecería 15 veces más que el minuto al que sustituye en 15m, y 240 en 4h (revisor de Inc-4,
    m-1).

    :param volume: el de la barra de la estrategia.
    :param share: la parte de ella que dura una barra de ejecución (1/15 con 1m en 15m).
    """
    lot = instrument.size_increment.as_decimal()
    lots = math.floor(Fraction(volume.as_decimal()) * share / Fraction(lot))
    return Quantity.from_str(f"{max(lots, 1) * lot:f}")


@dataclass(frozen=True)
class GapCover:
    """Qué ejecuta los minutos sin barra de ejecución (`gap_cover`)."""

    # Las velas elegidas, por su cierre: (escalón de la escalera, su índice entre las de él).
    candles: list[tuple[int, int]]
    flat: list[int]  # las barras de la estrategia cuyo cierre se ejecuta con una plana
    unexecuted: int  # minutos sin barra de ejecución que no cubre ninguna elegida


def gap_cover(
    strategy_ts: np.ndarray,
    exec_ts: np.ndarray,
    ladder: Sequence[tuple[int, np.ndarray]],
    exec_ns: int,
) -> GapCover:
    """Elige con qué velas se ejecutan los minutos sin barra de ejecución, y dónde va una plana.

    Un minuto es la barra de ejecución que cierra en él, y falta si no está. La ventana son los
    que cierran después de la primera barra de la estrategia y hasta la última. Una vela de la
    escalera cabe si todos sus minutos faltan y están en la ventana.
    - De fina a gruesa: una vela que cabe se elige si alguno de sus minutos no lo cubre ya una
      más fina, y al elegirla sustituye a las más finas que tenga dentro. Así, una gruesa solo
      se usa si las finas de dentro no la cubren entera, y de un minuto se encarga la más fina
      que no deja a medias a la que la contiene.
    - Una plana en cada cierre de la estrategia (también el primero) sin su barra de ejecución y
      sin elegida que cierre ahí: los bordes de un hueco que solo coge parte de una vela.
    - Lo demás no se ejecuta.

    Nunca dos sobre el mismo minuto ni una sobre un minuto que tiene su barra: las velas de la
    escalera van anidadas (cada intervalo divide al siguiente, alineados), así que dos velas o
    no se tocan o una contiene a la otra, y la que contiene sustituye.

    :param strategy_ts: los cierres (`ts_init`, ns) de las barras de la estrategia, en orden;
        `exec_ts`, los de las de ejecución que hay entre la primera y la última.
    :param ladder: por intervalo, de fino a grueso, su duración (ns) y los cierres de sus velas.
        Alineadas: cada cierre, en un múltiplo de su intervalo (lo comprueba `fill_gaps`).
    :param exec_ns: la duración de una barra de ejecución, en ns.
    """
    # Con signo: los cierres se restan, y en uint64 (como los da pyarrow) la resta desborda.
    strategy_ts, exec_ts = (np.asarray(ts, dtype="int64") for ts in (strategy_ts, exec_ts))
    first = int(strategy_ts[0])
    n = (int(strategy_ts[-1]) - first) // exec_ns
    have = np.zeros(n + 1, dtype=bool)  # el minuto k cierra en first + k · exec_ns
    have[-(-(exec_ts - first) // exec_ns)] = True
    before = np.concatenate([[0], np.cumsum(have)])  # cuántos hay antes de cada minuto
    owner = np.full(n + 1, -1)  # la elegida que cubre cada minuto: su puesto en `picked`
    picked: list[tuple[int, int]] = []
    for step, (ns, closes) in enumerate(ladder):
        since = np.asarray(closes, dtype="int64") - first
        hi = since // exec_ns
        lo = hi - ns // exec_ns + 1
        fits = (since % exec_ns == 0) & (lo >= 1) & (hi <= n)
        fits[fits] = before[hi[fits] + 1] == before[lo[fits]]
        for i in np.flatnonzero(fits):
            if (owner[lo[i] : hi[i] + 1] < 0).any():
                owner[lo[i] : hi[i] + 1] = len(picked)
                picked.append((step, int(i)))
    at_close = (strategy_ts - first) // exec_ns
    flat = np.flatnonzero(~have[at_close] & (owner[at_close] < 0))
    return GapCover(
        candles=[picked[k] for k in dict.fromkeys(owner[owner >= 0].tolist())],
        flat=[int(i) for i in flat],
        unexecuted=int((~have[1:] & (owner[1:] < 0)).sum()),
    )


def incubation_metrics(fill: GapFill | None) -> dict:
    """Devuelve las métricas que solo lleva un run en el modo de incubación (ninguna, sin él)."""
    if fill is None:
        return {}
    return {
        "incubation": True,
        "gap_minutes_coarse": sum(fill.coarse.values()),
        "gap_closes_flat": fill.flat,
        "gap_minutes_unexecuted": fill.unexecuted,
    }


def gap_warnings(fill: GapFill | None, exec_bar: str) -> list[dict[str, str]]:
    """Avisa de los minutos sin barra de ejecución de un run en el modo de incubación."""
    if fill is None or not (fill.coarse or fill.flat or fill.unexecuted):
        return []
    coarse = sum(fill.coarse.values())
    by = ", ".join(f"{name}: {minutes}" for name, minutes in fill.coarse.items())
    return [
        warning(
            "gap_execution",
            f"{coarse + fill.unexecuted} minutes without a {exec_bar} bar: {coarse} executed on "
            f"coarser candles{f' ({by})' if by else ''} and {fill.unexecuted} not executed; "
            f"{fill.flat} strategy closes executed on a flat bar at their close",
        )
    ]


def stop_warnings(metrics: dict, exec_bar: str = "1m") -> list[dict[str, str]]:
    """Avisa de lo que los stops y takes pudieron hacer mejor de lo real (`stops.Tally`).

    Si el run envió alguno, siempre: los dispara la vela, y no el mark.

    :param exec_bar: la vela de ejecución; por defecto, la única con que se congela y se incuba.
    """
    out = []
    if "stops_filled" in metrics:
        out.append(
            warning(
                "stops_on_candles",
                f"stops and takes triggered by the {exec_bar} candle, not by Hyperliquid's mark "
                "price, with a slippage measured on five weeks of it; inside a candle the price "
                "can have zigzagged between them, and then the run comes out better than it would "
                "have",
            )
        )
    if metrics.get("positions_without_their_stop"):
        out.append(warning("position_without_its_stop", stops.unprotected_text(metrics)))
    if metrics.get("coarse_stop_minutes"):
        out.append(warning("stops_on_coarse_candles", coarse_stops_text(metrics)))
    if metrics.get("round_trips_past_stop"):
        out.append(warning("round_trips_past_stop", round_trips_text(metrics)))
    return out


def turn_warnings(turns: dict, liquidated: bool) -> list[dict[str, str]]:
    """Avisa de los fills que dieron la vuelta a una posición aislada: su margen no está cerrado.

    Aparte, si además el run se liquidó o alguna vuelta se quedó sin saldo (`margin.turns_texts`).
    """
    texts = margin.turns_texts(turns, liquidated)
    codes = ("isolated_turns", "isolated_turns_short")
    return [warning(code, text) for code, text in zip(codes, texts, strict=True) if text]


def round_trips_text(metrics: dict) -> str:
    """Escribe las idas y vueltas que se saltaron su stop, para el run y el veredicto.

    Con lo que se estima que mejoraron el run, y que puede ser más: nunca como un máximo.
    """
    n = metrics["round_trips_past_stop"]
    return (
        f"{n} {'candle' if n == 1 else 'candles'} opened and closed (or reduced) a position and "
        "also reached the stop sent on one of those fills: if the price went to the stop first, "
        "the round trip was not earned. Estimate of how much better the run came out for it: "
        f"{metrics['round_trip_estimate']:.2f} USDC "
        f"({metrics['round_trip_estimate_share']:.2%} of the equity, adding candles up). It can be "
        "more: the estimate does not see the stops the strategy would have sent with the prices "
        "in the other order, a liquidation in that order, nor what came after the candle"
    )


def coarse_stops_text(metrics: dict) -> str:
    """Escribe lo que los stops y takes hicieron en velas gruesas, para el run y el veredicto."""
    return (
        f"{metrics['coarse_stop_minutes']} minutes executed on candles coarser than 1m with stops "
        f"or takes alive ({metrics['coarse_stop_minutes_answered']} of them with a stop sent "
        f"inside the candle); filled there: {metrics['coarse_stops_filled']} stops and "
        f"{metrics['coarse_takes_filled']} takes, net PnL {metrics['coarse_stops_pnl']:+.2f} USDC; "
        "inside such a candle they can come out better than minute by minute"
    )


@dataclass(frozen=True)
class Coverage:
    """Cuánto cubren las barras de ejecución a las de la estrategia (`coverage`)."""

    # Barras de la estrategia sin ninguna de ejecución dentro; sin ninguna de ejecución en todo el
    # tramo, todas (y al menos 1, para que una sola barra de la estrategia también se niegue).
    without: int
    missing: float  # barras de ejecución que faltan dentro de las de la estrategia
    expected: int  # las que habría sin huecos


def coverage(
    strategy_ts: np.ndarray, exec_ts: np.ndarray, strategy_ns: int, exec_ns: int
) -> Coverage:
    """Cuenta las barras de ejecución que faltan dentro de las de la estrategia.

    Cada barra de la estrategia (salvo la primera, cuyo interior no se usa) necesita alguna de
    ejecución dentro; si no, el funding y la liquidación de ese tramo no se vigilarían. La
    comparten el runner (`execution_bars`) y la referencia de hold (`hold_ref.check_coverage`),
    que tiene que negarse con la misma regla.

    :param strategy_ts: y `exec_ts`, los cierres (`ts_init`, ns) de cada barra, en orden.
    :param strategy_ns: y `exec_ns`, la duración de una barra de cada tipo, en ns.
    """
    ends = strategy_ts[1:]
    starts = ends - strategy_ns
    inside = np.searchsorted(exec_ts, ends, side="right") - np.searchsorted(
        exec_ts, starts, side="right"
    )
    without = int((inside == 0).sum()) if len(exec_ts) else max(len(ends), 1)
    expected = (ends - starts) // exec_ns
    missing = float(np.clip(expected - inside, 0, None).sum())
    return Coverage(without, missing, int(expected.sum()))


def with_size_precision(bars: list[Bar], instrument: Instrument) -> list[Bar]:
    """Devuelve las barras con el volumen a la precisión de tamaño del instrumento.

    El motor de matching lo exige (los volúmenes de Binance traen 3 decimales; los tamaños de
    Hyperliquid, 5).
    """
    if bars[0].volume.precision == instrument.size_precision:
        return bars
    cols = [
        np.array([getattr(b, c).as_double() for b in bars])
        for c in ("open", "high", "low", "close", "volume")
    ]
    ts = np.array([b.ts_init for b in bars], dtype="uint64")
    return Bar.from_raw_arrays_to_list(
        bars[0].bar_type, bars[0].open.precision, instrument.size_precision, *cols, ts, ts.copy()
    )


def supported_orders_only(engine: BacktestEngine) -> None:
    """Falla si la estrategia envió órdenes que el simulador no modela.

    Solo modela órdenes a mercado, límites sin caducidad (GTC, post-only o no) o IOC, y stops y
    takes reduce-only con su límite de tolerancia, que es lo que cubren los tests
    (docs/backtest.md), enviadas tal cual: una emulada o una de un algoritmo de ejecución no siguen
    el camino en que se comprueba el margen (`HyperliquidModule.guard_orders`). Las listas de
    órdenes y las modificaciones hacen fallar el run ahí mismo (`HyperliquidModule.before_risk`).

    :raises NotImplementedError: si hay alguna.
    """
    other = {why for o in engine.cache.orders() if (why := unsupported(o)) is not None}
    if other:
        raise NotImplementedError(
            "the backtest only simulates market orders, limits (GTC or IOC) and reduce-only stops "
            f"and takes with a limit price, and the strategy sent {sorted(other)}"
        )


# Los que se llenan a cualquier precio, y el tipo con tolerancia que hay que enviar en su lugar.
WITHOUT_TOLERANCE = {
    OrderType.STOP_MARKET: OrderType.STOP_LIMIT,
    OrderType.MARKET_IF_TOUCHED: OrderType.LIMIT_IF_TOUCHED,
}


def unsupported(order: Order) -> str | None:
    """Dice por qué el simulador no modela `order`, o None si la modela.

    Una límite, solo GTC o IOC: Hyperliquid no tiene límites con caducidad (el adaptador de
    Nautilus 1.231 deniega en live todo lo que no sea eso), y el motor de backtest caduca una GTD
    al acabar cada tick, cosa que el camino de la barra no prevé (`venue.walk`). Post-only (`Alo`)
    e IOC son dos `tif` distintos en Hyperliquid: una orden no puede ser las dos cosas.

    Un stop o un take, solo como los de Hyperliquid: un disparo que cierra y una límite GTC de
    tolerancia, en él o más allá (docs/backtest.md, "Stops y takes"). Un `STOP_MARKET` o un
    `MARKET_IF_TOUCHED` los llena el motor siempre, a cualquier precio.
    """
    # El trigger con que nació: al soltarla, el emulador se lo quita a la orden.
    if order.init_event.emulation_trigger != TriggerType.NO_TRIGGER:
        return "emulated orders"
    if order.exec_algorithm_id is not None:
        return "orders of an execution algorithm"
    if order.contingency_type != ContingencyType.NO_CONTINGENCY:
        return "orders linked to others (OTO, OCO or OUO)"
    if order.order_type == OrderType.MARKET:
        return None
    if order.order_type == OrderType.LIMIT:
        if order.time_in_force not in (TimeInForce.GTC, TimeInForce.IOC):
            return f"LIMIT with time in force {order.time_in_force.name}"
        if order.is_post_only and order.time_in_force == TimeInForce.IOC:
            return "LIMIT IOC with post-only"
        return None
    name = order.order_type.name
    if order.order_type in WITHOUT_TOLERANCE:
        return (
            f"{name} (send a {WITHOUT_TOLERANCE[order.order_type].name} with its slippage "
            "tolerance as limit price: exchange_rules.tolerance_price)"
        )
    if order.order_type not in TRIGGER_TYPES:
        return name
    if not order.is_reduce_only:
        return f"{name} without reduce-only"
    if order.time_in_force != TimeInForce.GTC:
        return f"{name} with time in force {order.time_in_force.name}"
    if order.is_post_only:
        return f"{name} with post-only"
    buys = order.side == OrderSide.BUY
    if order.price < order.trigger_price if buys else order.price > order.trigger_price:
        return f"{name} whose limit is not at or beyond its trigger"
    return None


def resolve_strategy(cfg: RunConfig, catalog: ParquetDataCatalog) -> RunConfig:
    """Deja que la estrategia complete sus parámetros (p. ej. el rango de un grid).

    Si su módulo define `resolve_params(params, cfg, catalog)`, la config devuelta lleva los
    parámetros resueltos, y así la guardada repite la ejecución. También construye su config
    para validarla antes de cargar ningún dato.

    :raises MissingData: con `before_start`, si a la estrategia le faltan las barras previas con
        que resuelve sus parámetros (su `MissingBars`: no puede importar este módulo).
    """
    module, cls_name = strategy_module(cfg)
    if hasattr(module, "resolve_params"):
        try:
            params = module.resolve_params(cfg.strategy.params, cfg, catalog)
        except MissingBars as exc:
            missing = MissingData(str(exc))
            missing.before_start = True
            raise missing from exc
        cfg = dataclasses.replace(cfg, strategy=dataclasses.replace(cfg.strategy, params=params))
    getattr(module, cls_name + "Config")(
        instrument_id=InstrumentId.from_str(cfg.data.instrument),
        bar_type=bar_type(cfg.data.instrument, INTERVALS[cfg.data.bar]),
        **cfg.strategy.params,
    )
    return cfg


def orders(
    engine: BacktestEngine,
    after_liquidation: set[str],
    margin_rejected: dict[str, str],
    margin_canceled: dict[str, float] | None = None,
) -> pd.DataFrame:
    """Resume el informe de órdenes de Nautilus: una fila por orden, con su estado final.

    :param after_liquidation: las órdenes que el motor llenó tras la liquidación, sin que el
        simulador lo viera (el cierre de la estrategia al pararse): no se borran, pero se marcan
        (`after_liquidation`), y alguno de sus fills (quizá todos) no está en los del run. Se
        marca también una llenada en parte antes: su `filled_qty`, su `avg_px` y su estado
        cuentan fills que no ocurrieron, y eso es lo que avisa la marca.
    :param margin_rejected: el motivo de Hyperliquid de cada orden que el simulador denegó por
        margen, por su id (`reject_reason`; None en las demás, y la columna falta en los runs
        anteriores a la regla).
    :param margin_canceled: lo que se canceló por margen al ir a llenarse cada orden, por su id
        (`margin_canceled`, en BTC; NaN en las demás, y la columna falta en los runs anteriores).

    Si el run envió algún stop, take o límite reduce-only, tres columnas más: `submitted_qty`, lo
    que se envió (el motor recorta `quantity` a la posición cuando una reduce-only la agota),
    `trigger_price` (NaN en las que no se disparan) y `reduce_only`. En los demás, ninguna.
    """
    canceled = margin_canceled or {}
    rep = engine.trader.generate_orders_report()
    if rep.empty:
        return pd.DataFrame(columns=ORDER_COLUMNS)
    # Las columnas del informe dependen de los tipos de orden (una de mercado no trae `price`).
    rep = rep.reset_index()

    def col(name: str, default: object) -> pd.Series:
        return rep[name] if name in rep else pd.Series(default, index=rep.index)

    sent = {str(o.client_order_id): o for o in engine.cache.orders()}
    waiting = [sent[i] for i in rep.client_order_id.astype(str)]
    table = pd.DataFrame(
        {
            "client_order_id": rep.client_order_id.astype(str),
            "type": rep.type.astype(str),
            "side": rep.side.astype(str),
            "quantity": rep.quantity.astype(float),
            "price": pd.to_numeric(col("price", np.nan), errors="coerce"),
            "post_only": col("is_post_only", False).astype(bool),
            "status": rep.status.astype(str),
            "filled_qty": rep.filled_qty.astype(float),
            "avg_px": pd.to_numeric(col("avg_px", np.nan), errors="coerce"),
            "submitted": pd.to_datetime(rep.ts_init.astype("int64"), utc=True),
            "last_event": pd.to_datetime(rep.ts_last.astype("int64"), utc=True),
            "after_liquidation": rep.client_order_id.astype(str).isin(after_liquidation),
            # Siempre de texto, también si ninguna se rechazó (todo nulos).
            "reject_reason": pd.Series(
                [margin_rejected.get(i) for i in rep.client_order_id.astype(str)],
                index=rep.index,
                dtype="str",
            ),
            "margin_canceled": pd.Series(
                [canceled.get(i, np.nan) for i in rep.client_order_id.astype(str)],
                index=rep.index,
                dtype="float64",
            ),
        }
    )
    if any(
        o.order_type in TRIGGER_TYPES or (o.is_reduce_only and o.order_type == OrderType.LIMIT)
        for o in waiting
    ):
        table["submitted_qty"] = [o.init_event.quantity.as_double() for o in waiting]
        table["trigger_price"] = [
            o.trigger_price.as_double() if o.has_trigger_price else np.nan for o in waiting
        ]
        table["reduce_only"] = [o.is_reduce_only for o in waiting]
    return table.sort_values(["submitted", "client_order_id"], ignore_index=True)


ORDER_COLUMNS = [
    "client_order_id", "type", "side", "quantity", "price", "post_only", "status", "filled_qty",
    "avg_px", "submitted", "last_event", "after_liquidation", "reject_reason", "margin_canceled",
]  # fmt: skip


def strategy(cfg: RunConfig, instrument_id: InstrumentId, btype: BarType) -> Strategy:
    """Instancia la estrategia de `cfg.strategy.path` con su clase de config y sus parámetros."""
    module, cls_name = strategy_module(cfg)
    config_cls = getattr(module, cls_name + "Config")
    config = config_cls(instrument_id=instrument_id, bar_type=btype, **cfg.strategy.params)
    return getattr(module, cls_name)(config)


def strategy_module(cfg: RunConfig) -> tuple[ModuleType, str]:
    """Importa el módulo de `cfg.strategy.path` ("módulo:Clase") y devuelve también la clase."""
    module_name, cls_name = cfg.strategy.path.split(":")
    if module_name not in sys.modules:
        trials.loaded_strategy_sha256(cfg.strategy.path)  # el código que se va a importar
    return importlib.import_module(module_name), cls_name


def funding_schedule(
    catalog: ParquetDataCatalog, cfg: RunConfig, first_ns: int, last_ns: int
) -> list[FundingPayment]:
    """Construye el calendario de funding entre la primera y la última barra.

    Es el funding de Hyperliquid y, antes de que empiece su historia, los pagos del instrumento
    proxy multiplicados por el factor, a sus propias horas.
    """
    v = cfg.venue
    hl = catalog.query(FundingRateUpdate, identifiers=[v.funding_instrument])
    # Ambos exchanges pagan unos ms después de la hora en punto: la hora del primer pago de
    # Hyperliquid ya es suya, y el pago del proxy en esa hora no cuenta.
    hl_start = hl[0].ts_event // HOUR_NS * HOUR_NS if hl else last_ns + 1
    real = [
        (u.ts_event, float(u.rate), u.interval / 60, False)
        for u in hl
        if first_ns <= u.ts_event <= last_ns
    ]
    if not v.funding_proxy_instrument:
        # Sin instrumento proxy: una tasa fija por hora (el intercepto), cada hora en punto más
        # 1 ms, como pagan los exchanges. Así se ejecutaban las configs antiguas.
        hours = range(-(-first_ns // HOUR_NS), min(hl_start, last_ns + 1) // HOUR_NS + 1)
        fixed = [(h * HOUR_NS + 1_000_000, v.funding_proxy_intercept, 1.0, True) for h in hours]
        return [f for f in fixed if f[0] < hl_start and f[0] <= last_ns] + real
    proxy = catalog.query(FundingRateUpdate, identifiers=[v.funding_proxy_instrument])
    if first_ns < hl_start:
        check_proxy_covers(proxy, first_ns, min(hl_start, last_ns), v.funding_proxy_instrument)
    return [
        (
            u.ts_event,
            v.funding_proxy_intercept * u.interval / 60 + v.funding_proxy_factor * float(u.rate),
            u.interval / 60,
            True,
        )
        for u in proxy
        if first_ns <= u.ts_event <= last_ns and u.ts_event < hl_start
    ] + real


def check_cost_totals(trades: pd.DataFrame, fills: pd.DataFrame) -> None:
    """Falla si las operaciones no reparten exactamente las comisiones y el slippage de los fills.

    El slippage se reparte por las órdenes de apertura y cierre de cada posición; una sola orden
    que le dé la vuelta (cerrar y abrir a la vez, posible en un grid) contaría dos veces.
    """
    for trade_col, fill_col in (("commissions", "commission"), ("slippage", "slippage")):
        by_trade = float(trades[trade_col].sum())
        by_fill = float(fills[fill_col].sum()) if len(fills) else 0.0
        if not math.isclose(by_trade, by_fill, rel_tol=1e-9, abs_tol=1e-6):
            raise RuntimeError(
                f"{trade_col}: trades add up to {by_trade} and fills to {by_fill}; "
                "costs are split wrongly between positions"
            )


def check_proxy_covers(proxy: list, start_ns: int, end_ns: int, name: str) -> None:
    """Falla si el funding proxy no cubre el tramo sin funding de Hyperliquid.

    Sin esto, un catálogo sin el proxy (o un identificador mal escrito) daría un backtest sin
    funding en ese tramo, sin avisar. Se tolera un intervalo de pago (8 h) en cada extremo:
    BTCUSDT empieza el 2019-12-31 y su funding, el 2020-01-01.

    :raises MissingData: si no lo cubre.
    """
    tolerance = 8 * HOUR_NS
    if (
        not proxy
        or proxy[0].ts_event > start_ns + tolerance
        or (proxy[-1].ts_event < end_ns - tolerance)
    ):
        have = f"{iso(proxy[0].ts_event)} -> {iso(proxy[-1].ts_event)}" if proxy else "nada"
        raise MissingData(
            f"no Hyperliquid funding from {iso(start_ns)} to {iso(end_ns)}, and proxy {name!r} "
            f"does not cover it (the catalog has {have}); ingest it or fix the id"
        )


def iso(ts_ns: int) -> str:
    """Formatea un instante en nanosegundos como fecha y hora UTC legibles."""
    return f"{pd.Timestamp(ts_ns, tz='UTC'):%Y-%m-%d %H:%M}"


def trades(engine: BacktestEngine, module: HyperliquidModule, capital: float) -> pd.DataFrame:
    """Construye una fila por ciclo de posición (plano -> abierta -> plano) del informe de Nautilus.

    `realized_pnl` es el de Nautilus (PnL de precio menos comisiones); `funding` es lo pagado con la
    posición abierta, y `slippage` lo que costaron sus órdenes taker más allá del cierre de la
    barra; `net_pnl` = realized_pnl + funding - slippage.

    `mae` y `mfe` son el PnL no realizado más negativo y más positivo de la posición en cada barra
    de ejecución, solo por precio (sin comisiones, deslizamiento ni funding); `*_return`, sobre la
    equity al abrir. `liq_distance_worst` es lo más cerca que estuvo de liquidar al peor precio de
    cada barra. Los tres los anota el módulo (`HyperliquidModule`, en cada fill y en cada barra).

    Una posición que sigue abierta al final tiene `closed=False` y no tiene salida. Las posiciones
    posteriores a una liquidación se descartan (`in_opening_order`), y la que cerró la liquidación
    la tiene como salida.
    """
    rep = engine.trader.generate_positions_report()
    if not rep.empty:
        rep = in_opening_order(engine, module, rep)
    if rep.empty:
        return pd.DataFrame(columns=TRADE_COLUMNS)
    opened = pd.to_datetime(rep.ts_opened, utc=True).dt.as_unit("ns")
    t = pd.DataFrame(
        {
            "opened": opened,
            "closed_at": pd.to_datetime(rep.ts_closed, utc=True).dt.as_unit("ns"),
            "side": rep.entry.map({"BUY": "long", "SELL": "short"}),
            "quantity": rep.peak_qty.astype(float),
            "entry_px": rep.avg_px_open.astype(float),
            "exit_px": pd.to_numeric(rep.avg_px_close, errors="coerce"),
            "commissions": rep.commissions.map(commissions_paid),
            "realized_pnl": rep.realized_pnl.map(money),
            "slippage": slippage_per_trade(module.fill_rows, opened),
            "liquidated": False,
        }
    ).reset_index(drop=True)
    t.loc[t.closed_at.isna(), "exit_px"] = float("nan")
    if liq := module.liquidation:
        at = pd.Timestamp(liq["ts"], tz="UTC")
        # La liquidada es la última abierta: con netting solo hay una a la vez. (Por fecha de
        # cierre no se distingue: la que cerró un fill de esa misma barra también cierra en `at`.)
        # Si dentro de la barra la posición dio dos vueltas, se abrieron dos en ese instante: es
        # la última de su lado.
        side = "long" if liq["position"] > 0 else "short"
        hit = t.index == t.index[(t.opened == t.opened.max()) & (t.side == side)][-1]
        t.loc[hit, "slippage"] += liq["slippage"]
        t.loc[hit, ["closed_at", "exit_px", "commissions", "realized_pnl", "liquidated"]] = [
            at,
            liq["price"],
            liq["commissions"],
            liq["realized_pnl"],
            True,
        ]
    t["closed"] = t.closed_at.notna()
    t["funding"] = funding_between(module.funding_rows, t.opened, t.closed_at)
    t["net_pnl"] = t.realized_pnl + t.funding - t.slippage
    t["equity_at_open"] = equity_before(module.equity_rows, t.opened, capital)
    t["net_return"] = t.net_pnl / t.equity_at_open
    t[CYCLE_COLUMNS] = cycles_per_trade(module.cycles, t.opened)
    t["mae_return"] = t.mae / t.equity_at_open
    t["mfe_return"] = t.mfe / t.equity_at_open
    return t[TRADE_COLUMNS]


def commissions_paid(amounts: Sequence[str]) -> float:
    """Suma las comisiones de una posición, que el informe de Nautilus trae como textos."""
    return sum(map(money, amounts))


def in_opening_order(
    engine: BacktestEngine, module: HyperliquidModule, rep: pd.DataFrame
) -> pd.DataFrame:
    """Ordena el informe de posiciones de Nautilus por el fill que abrió cada una.

    Nautilus lo ordena por apertura, cierre e id, y el id de una posición ya cerrada acaba en un
    uuid4 (`Cache.snapshot_position`): dos que se abren y se cierran en la misma barra salían
    en un orden distinto en cada run, y con él se cruzaban sus ciclos (`cycles_per_trade`: MAE,
    MFE y distancia a la liquidación) y el reparto del deslizamiento. El orden de verdad lo da
    el fill que abrió cada una, por el puesto en que el módulo lo vio (`fill_rows`).

    Las que el motor abre tras una liquidación no ocurrieron y se quitan. Por ese mismo fill, que el
    módulo ya no ve, y no por la fecha: puede llevar la de la liquidación. Si la estrategia
    respondió a un fill de la barra que liquida (repone una límite, pone un stop), su orden sigue
    en camino, y al vaciarla el motor llena también las límites que esa barra dejó a propósito sin
    llenar (`HyperliquidModule.fill_book`), que pueden darle la vuelta a la posición. Sin
    liquidación no se quita ninguna: una que el módulo no viera hace fallar el run.
    """
    seen = {row["trade_id"]: i for i, row in enumerate(module.fill_rows)}
    held = [*engine.cache.positions(), *engine.cache.position_snapshots()]
    opened_by = {p.id.value: p.events[0].trade_id.value for p in held}
    if module.liquidation:
        rep = rep[[opened_by[i] in seen for i in rep.index]]
    rank = [seen.get(opened_by[i], len(seen)) for i in rep.index]
    return rep.iloc[np.argsort(rank, kind="stable")]


TRADE_COLUMNS = [
    "opened", "closed_at", "side", "quantity", "entry_px", "exit_px", "commissions",
    "realized_pnl", "funding", "slippage", "net_pnl", "equity_at_open", "net_return", "mae",
    "mae_return", "mfe", "mfe_return", "liq_distance_worst", "closed", "liquidated",
]  # fmt: skip
CYCLE_COLUMNS = ["mae", "mfe", "liq_distance_worst"]  # las que el módulo anota por ciclo


def cycles_per_trade(cycles: list[dict], opened: pd.Series) -> np.ndarray:
    """Pone a cada posición las cifras de su ciclo en el módulo (`CYCLE_COLUMNS`).

    El módulo anota los ciclos en orden de apertura; `opened` es la apertura de cada posición.

    :raises RuntimeError: si el módulo no vio tantos ciclos como posiciones da Nautilus.
    """
    if len(cycles) != len(opened):
        raise RuntimeError(
            f"the module saw {len(cycles)} position cycles and Nautilus reports {len(opened)}"
        )
    # El puesto de cada posición en orden de apertura, que es el índice de su ciclo.
    rank = np.argsort(np.argsort(opened.astype("int64").to_numpy(), kind="stable"), kind="stable")
    return pd.DataFrame(cycles, columns=CYCLE_COLUMNS).to_numpy()[rank]


def slippage_per_trade(rows: list[dict], opened: pd.Series) -> np.ndarray:
    """Reparte el deslizamiento de cada fill entre las posiciones (ciclos) que toca.

    Recorre los fills en orden con la posición neta: lo que cierra va a la posición abierta y lo
    que abre, a la siguiente. Una sola orden que da la vuelta a la posición se reparte por
    cantidad, igual que Nautilus reparte su comisión. `opened`: apertura de cada ciclo.
    """
    cycles = np.argsort(opened.astype("int64").to_numpy(), kind="stable")
    out = np.zeros(len(opened))
    i, pos = -1, 0.0
    for r in rows:
        qty = r["side"] * r["qty"]
        closing = min(abs(qty), abs(pos)) if pos * qty < 0 else 0.0
        if closing:
            out[cycles[i]] += r["slippage"] * closing / abs(qty)
        if abs(qty) > closing:  # abre o amplía
            if pos == 0 or pos * qty < 0:
                i += 1  # un ciclo nuevo
            out[cycles[i]] += r["slippage"] * (abs(qty) - closing) / abs(qty)
        pos = round(pos + qty, 9)  # sin restos de coma flotante que fingan una posición
    return out


def money(m: Money | str) -> float:
    """Pasa a float un Money de Nautilus o su texto ("1.23 USDC")."""
    # Ni isinstance ni hasattr estrechan el tipo: Money viene de Cython, sin stubs.
    as_double = getattr(m, "as_double", None)
    return as_double() if as_double else float(str(m).split()[0])


def funding_between(rows: list[dict], opened: pd.Series, closed: pd.Series) -> list[float]:
    """Suma el funding pagado en (opened, closed] por cada posición; si sigue abierta, hasta el fin.

    El intervalo es abierto por la izquierda porque un pago que vence justo cuando la posición
    cambia se cobró antes del cambio.
    """
    ts = np.array([r["ts"] for r in rows], dtype="int64")
    cum = np.concatenate([[0.0], np.cumsum([r["payment"] for r in rows])])
    a = np.searchsorted(ts, opened.astype("int64").to_numpy(), side="right")
    end = closed.fillna(pd.Timestamp.max.tz_localize("UTC")).astype("int64").to_numpy()
    b = np.searchsorted(ts, end, side="right")
    return list(cum[b] - cum[a])


def equity_before(rows: list[dict], at: pd.Series, capital: float) -> list[float]:
    """Devuelve la equity en la última barra antes de cada instante.

    Es decir, antes del fill de entrada y de su comisión.
    """
    ts = np.array([r["ts"] for r in rows], dtype="int64")
    eq = np.array([capital] + [r["equity"] for r in rows])
    return list(eq[np.searchsorted(ts, at.astype("int64").to_numpy(), side="left")])


def data_files(
    catalog: ParquetDataCatalog,
    cfg: RunConfig,
    btype: BarType,
    exec_type: BarType,
    gap_types: Sequence[BarType] = (),
) -> list[Path]:
    """Lista los archivos del catálogo de los que depende la ejecución.

    :param gap_types: los tipos de barra de más que leyó el modo de incubación (`GapFill.types`).
    """
    root = Path(catalog.path) / "data"
    dirs = [
        *{root / "bar" / str(t) for t in (btype, exec_type, *gap_types)},
        root / "crypto_perpetual" / cfg.data.instrument,
        root / "funding_rate_update" / cfg.venue.funding_instrument,
        *([root / "funding_rate_update" / cfg.venue.funding_proxy_instrument]
          if cfg.venue.funding_proxy_instrument else []),
    ]  # fmt: skip
    return sorted(f for d in dirs for f in d.glob("*.parquet"))


def data_read_sha256(
    catalog: ParquetDataCatalog,
    cfg: RunConfig,
    types: set[BarType],
    instrument: Instrument,
    first_ns: int,
    last_ns: int,
) -> str:
    """Calcula la huella de los datos que lee un run: el instrumento y su tramo del catálogo.

    Las barras por `ts_init` y el funding por `ts_event`, de la primera a la última barra de la
    estrategia, como los leen strategy_bars, execution_bars y funding_schedule (y fill_gaps, en
    el modo de incubación: sus tipos de más van en `types`). Del funding de Hyperliquid, también
    dónde empieza, aunque sea antes del tramo: decide si dentro se usa el proxy (`hl_start` de
    funding_schedule). No cambia cuando la ingesta añade velas fuera del tramo, como la huella de
    los archivos (docs/backtest.md, "La huella de los datos"). Del instrumento quedan fuera sus
    horas, que la ingesta de Hyperliquid renueva.
    """
    root = Path(catalog.path) / "data"
    proxy = cfg.venue.funding_proxy_instrument
    funding = [cfg.venue.funding_instrument, *([proxy] if proxy else [])]

    def files(directory: Path) -> list[Path]:
        return sorted(directory.glob("*.parquet"))

    def rows(directory: Path, column: str) -> str:
        return store.rows_sha256(files(directory), column, first_ns, last_ns)

    described = type(instrument).to_dict(instrument)
    return trials.digest(
        {
            "instrument": {k: v for k, v in described.items() if k not in ("ts_event", "ts_init")},
            "bars": {str(t): rows(root / "bar" / str(t), "ts_init") for t in types},
            "funding": {i: rows(root / "funding_rate_update" / i, "ts_event") for i in funding},
            "hl_funding_start": store.first_value(
                files(root / "funding_rate_update" / cfg.venue.funding_instrument), "ts_event"
            ),
        }
    )
