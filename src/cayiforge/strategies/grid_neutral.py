"""Grid neutral aritmético: valida la máquina de órdenes límite, no es una estrategia para operar.

`levels` niveles equidistantes entre `lower` y `upper`. Al empezar, el nivel más cercano al precio
se queda vacío, y los de debajo llevan compras y los de encima ventas, todas límite post-only del
mismo tamaño. Cuando se llena una compra en el nivel i, se pone una venta en i + 1; cuando se llena
una venta en i, una compra en i − 1: siempre hay un nivel vacío junto al último fill. Parte sin
posición: al bajar el precio acumula largos y al subir, cortos.

Si una orden no se puede poner porque cruzaría (el precio ya pasó al otro lado de su nivel), queda
pendiente y se reintenta en cada barra. Para del todo cuando el cierre de una barra sale del rango
más de `stop_k` pasos, o cuando le rechazan o deniegan una orden: cancela las órdenes y cierra la
posición a mercado. Parado no envía más órdenes; solo vuelve a cerrar si una límite que ya
esperaba se llenó después de enviado el cierre.
"""

from decimal import Decimal

import pandas as pd
from nautilus_trader.config import PositiveInt, StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderCanceled, OrderDenied, OrderFilled, OrderRejected
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId
from nautilus_trader.model.objects import Quantity
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from nautilus_trader.trading.strategy import Strategy

from cayiforge.backtest.config import RunConfig
from cayiforge.backtest.exchange_rules import floor_lots, hl_price
from cayiforge.data.bars import INTERVALS, MissingBars, bar_type

MIN_ORDER_USDC = 10.0  # Hyperliquid rechaza órdenes de menos de 10 USD de nocional
# Valores por defecto, compartidos con resolve_params: en la clase de config de msgspec, el
# atributo de clase no es el valor sino un descriptor.
RANGE_DAYS = 30
LEVELS = 20
# Códigos de `grid_stop_reason`, explicados en metric_help.STOP_REASONS. Tras un rechazo o una
# denegación, el valor sigue con ": " y el motivo que da Nautilus.
OUT_OF_RANGE, ORDER_REJECTED, ORDER_DENIED = "out of range", "order rejected", "order denied"


class GridNeutralConfig(StrategyConfig, frozen=True):
    """Parámetros de `GridNeutral`; `resolve_params` completa los que faltan antes de empezar.

    :raises ValueError: al construirla, si los parámetros no tienen sentido.
    """

    instrument_id: InstrumentId
    bar_type: BarType
    lower: float | None = None  # sin fijar: mínimo de los `range_days` días previos al inicio
    upper: float | None = None  # sin fijar: máximo de esos mismos días
    range_days: PositiveInt = RANGE_DAYS
    levels: PositiveInt = LEVELS
    budget: float | None = None  # USDC que respaldan el grid; sin fijar: el capital de la cuenta
    leverage: float | None = None  # sin fijar: el de la cuenta
    stop_k: float = 1.0  # para al cerrar a más de stop_k pasos fuera del rango

    def __post_init__(self) -> None:
        if self.levels < 3:
            raise ValueError("levels: at least 3 are needed")
        if self.lower is not None and self.upper is not None and not 0 < self.lower < self.upper:
            raise ValueError(f"empty range: lower {self.lower} and upper {self.upper}")
        if self.stop_k < 0:
            raise ValueError("stop_k cannot be negative")
        if self.budget is not None and self.budget <= 0:
            raise ValueError("budget must be positive")


def resolve_params(params: dict, cfg: RunConfig, catalog: ParquetDataCatalog) -> dict:
    """Completa rango, presupuesto y apalancamiento para que la config guardada los fije.

    El rango sale de las barras de la estrategia en los `range_days` días previos a
    `cfg.data.start` (las de cierre en `[start − range_days, start)`), y solo si cubren esos días
    enteros. De las que cierran estrictamente entre `start − range_days` y
    `start`, tienen que estar la primera y la última (la primera cierra como muy tarde un
    intervalo después de `start − range_days`, y la última como pronto un intervalo antes de
    `start`), y en medio pueden faltar como mucho las que el run tolera sin vigilar
    (`max_unwatched_share`, un 1 % por defecto). Si no, no arranca, en vez de sacar el rango de
    menos barras: es falta de datos de antes de `start` (`MissingBars`, que el runner lanza como
    su `MissingData`, con `before_start`).
    Comprueba que cada nivel llegue al mínimo de orden de Hyperliquid.

    Con lo que devuelve, el runner avisa de la liquidación con el grid lleno
    (`runner.full_grid_warnings`), y lo hace por un contrato que no está en ningún tipo: reconoce
    una rejilla porque su módulo define `levels_prices(lower, upper, levels)` y `level_qty(params,
    lot)`, y lee de su config `lower`, `upper`, `levels`, `budget`, `leverage` y `stop_k`. Supone
    además lo que hace esta: aritmética, neutral (compras debajo y ventas encima), todas las
    órdenes del mismo tamaño y el stop a `stop_k` pasos fuera del rango. Otra rejilla (larga o
    corta, geométrica) que defina esas dos funciones tiene que cumplirlo o dar su propio aviso.

    :raises MissingBars: si faltan la primera o la última de esas barras, o más de las que se
        toleran, o no hay ninguna.
    :raises ValueError: además, antes de leer el catálogo, si `range_days` no es un entero
        positivo o falta `start` para calcular el rango; y si el tamaño por nivel queda por
        debajo del mínimo.
    """
    p = dict(params)
    p.setdefault("budget", cfg.account.capital)
    p.setdefault("leverage", cfg.account.leverage)
    if p.get("lower") is None or p.get("upper") is None:
        if cfg.data.start is None:
            raise ValueError("the grid sets its range from before `start`: set data.start")
        days = p.get("range_days", RANGE_DAYS)
        if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
            raise ValueError(f"range_days must be a positive whole number of days, not {days!r}")
        start = pd.Timestamp(cfg.data.start)
        start = start.tz_localize("UTC") if start.tz is None else start
        interval = INTERVALS[cfg.data.bar].delta
        btype = str(bar_type(cfg.data.instrument, INTERVALS[cfg.data.bar]))
        bars = catalog.bars(bar_types=[btype], start=start - pd.Timedelta(days=days), end=start)
        bars = [b for b in bars if b.ts_init < start.value]
        if not bars:
            raise MissingBars(f"no {btype} bars in the {days} days before {start}")
        # Las que deben estar: las que cierran en un múltiplo del intervalo estrictamente
        # entre `start − range_days` y `start` (la de justo `start − range_days`, si está, cuenta
        # para el rango, pero no se exige).
        step = interval.value
        lead = (start - pd.Timedelta(days=days)).value
        needed = range((lead // step + 1) * step, start.value, step)
        have = {b.ts_init for b in bars}
        first, last = (pd.Timestamp(ts, tz="UTC") for ts in (min(have), max(have)))
        whole = f"the grid takes its range from the {days} days before {start}, and"
        if needed and first.value > needed[0]:
            raise MissingBars(
                f"{whole} there are only {start - first} of {btype} bars (the first closes at "
                f"{first})"
            )
        if needed and last.value < needed[-1]:
            raise MissingBars(
                f"{whole} its {btype} bars stop at {last}: the last one must close at "
                f"{pd.Timestamp(needed[-1], tz='UTC')}"
            )
        missing = sum(ts not in have for ts in needed)
        share = cfg.data.max_unwatched_share
        if missing > share * len(needed):
            raise MissingBars(
                f"{whole} {missing} of the {len(needed)} {btype} bars that close in them are "
                f"missing, more than max_unwatched_share ({share:.2%})"
            )
        p.setdefault("lower", min(b.low.as_double() for b in bars))
        p.setdefault("upper", max(b.high.as_double() for b in bars))
    qty = float(level_qty(p, Decimal(cfg.rules.size_increment)))
    lowest = hl_price(p["lower"])  # el nivel de menos nocional
    if qty * lowest < MIN_ORDER_USDC:
        raise ValueError(
            f"{qty} BTC per level is {qty * lowest:.2f} USDC at the lowest level: Hyperliquid "
            f"requires {MIN_ORDER_USDC}"
        )
    return p


def level_qty(p: dict, lot: Decimal) -> Decimal:
    """Calcula el tamaño de cada nivel: presupuesto × apalancamiento repartido entre niveles.

    En BTC al precio medio del rango, redondeado hacia abajo al lote.
    """
    mid = (p["lower"] + p["upper"]) / 2
    return floor_lots(p["budget"] * p["leverage"] / p.get("levels", LEVELS) / mid, lot)


def levels_prices(lower: float, upper: float, levels: int) -> list[float]:
    """Calcula los niveles equidistantes, redondeados a la regla de precios de Hyperliquid."""
    step = (upper - lower) / (levels - 1)
    return [hl_price(lower + i * step) for i in range(levels)]


class GridNeutral(Strategy):
    """Grid neutral aritmético de órdenes límite post-only (ver el docstring del módulo)."""

    def __init__(self, config: GridNeutralConfig) -> None:
        if config.lower is None or config.upper is None:
            raise ValueError("lower and upper not set: pass the params through resolve_params")
        super().__init__(config)
        self.instrument = None
        self.prices: list = []  # Price de cada nivel
        self.step = (config.upper - config.lower) / (config.levels - 1)
        self.qty = None
        self.orders: dict[int, ClientOrderId] = {}  # nivel -> su orden viva
        self.level_of: dict[ClientOrderId, int] = {}
        self.side_of: dict[ClientOrderId, OrderSide] = {}
        self.pending: dict[int, OrderSide] = {}  # nivel -> lado de la orden que falta poner
        # Nivel -> respuesta que espera a que se llene la orden que aún lo ocupa (on_order_filled).
        self.deferred: dict[int, OrderSide] = {}
        self.stopped_at = None
        self.stop_reason: str | None = None
        self.fills = 0
        # Ciclos cerrados: fills que reducen |posición|, es decir, que cierran una compra con una
        # venta más arriba (o al revés). Un fill que amplía la posición abre un ciclo.
        self.round_trips = 0
        self.position = 0.0  # según los fills del grid

    def on_start(self) -> None:
        """Calcula niveles y tamaño, y se suscribe a las barras."""
        c = self.config
        self.instrument = self.cache.instrument(c.instrument_id)
        self.prices = [
            self.instrument.make_price(p) for p in levels_prices(c.lower, c.upper, c.levels)
        ]
        self.subscribe_bars(c.bar_type)

    def on_bar(self, bar: Bar) -> None:
        """Monta el grid en la primera barra, reintenta lo pendiente y vigila el stop.

        Parado, solo cierra lo que haya quedado abierto (`close_leftover`).
        """
        if self.stopped_at is not None:
            self.close_leftover()
            return
        close = bar.close.as_double()
        if self.qty is None:
            self.build(close)
        c = self.config
        if not c.lower - c.stop_k * self.step <= close <= c.upper + c.stop_k * self.step:
            self.stop_grid(bar.ts_init)
            return
        for level, side in sorted(self.pending.items()):
            self.place(level, side, close)

    def build(self, close: float) -> None:
        """Pone las órdenes iniciales, dejando vacío el nivel más cercano a `close`."""
        c = self.config
        params = {"lower": c.lower, "upper": c.upper, "budget": c.budget, "leverage": c.leverage,
                  "levels": c.levels}  # fmt: skip
        self.qty = Quantity.from_str(
            f"{level_qty(params, self.instrument.size_increment.as_decimal()):f}"
        )
        empty = min(range(c.levels), key=lambda i: abs(self.prices[i].as_double() - close))
        for i in range(c.levels):
            if i != empty:
                self.place(i, OrderSide.BUY if i < empty else OrderSide.SELL, close)

    def close_leftover(self) -> None:
        """Vuelve a cerrar la posición que quedó abierta tras pararse.

        Si la parada llega a mitad de barra (una denegación al responder a un fill), la
        cancelación y el cierre no llegan al exchange hasta el final de esa barra: una límite que
        ya esperaba puede llenarse antes, y el cierre se calculó sin ella. Solo cuando ya no queda
        ninguna orden viva ni en vuelo: la cancelación y el primer cierre han terminado.
        """
        iid = self.config.instrument_id
        if self.portfolio.is_flat(iid):
            return
        alive = self.cache.orders_open(instrument_id=iid, strategy_id=self.id)
        if not alive and not self.cache.orders_inflight(instrument_id=iid, strategy_id=self.id):
            self.close_all_positions(iid)

    def place(self, level: int, side: OrderSide, close: float) -> None:
        """Pone la límite de un nivel, o la deja pendiente si cruzaría con el cierre `close`."""
        price = self.prices[level].as_double()
        crosses = price >= close if side == OrderSide.BUY else price <= close
        if crosses:
            self.pending[level] = side
        else:
            self.submit(level, side)

    def submit(self, level: int, side: OrderSide) -> None:
        """Envía la límite post-only de un nivel, si no tiene ya una. Parado, no envía nada."""
        if self.stopped_at is not None:
            return
        self.pending.pop(level, None)
        if level in self.orders:
            return
        order = self.order_factory.limit(
            self.config.instrument_id, side, self.qty, self.prices[level], post_only=True
        )
        self.orders[level] = order.client_order_id
        self.level_of[order.client_order_id] = level
        self.side_of[order.client_order_id] = side
        self.submit_order(order)

    def on_order_filled(self, event: OrderFilled) -> None:
        """Responde a una límite llena con la opuesta en el nivel de al lado.

        Aguanta fills del mismo instante en cualquier orden: si el nivel de la
        respuesta aún tiene en el libro una orden del mismo lado que la recién llenada, el precio
        la cruzó antes, pero su fill llega después (en Nautilus 1.231, cerca de un precio en que
        se desborda su clave de orden). La respuesta espera a ese fill (`deferred`) en vez de
        perderse, y se pone tras la respuesta del propio fill. Una orden aún en vuelo (enviada en
        esta barra, sin aceptar) no la retiene: no estaba en el libro, y la respuesta se descarta
        como siempre que su nivel está ocupado.
        """
        level = self.level_of.get(event.client_order_id)
        order = self.cache.order(event.client_order_id)
        if level is None or not order.is_closed or self.stopped_at is not None:
            return
        self.fills += 1
        buy = event.order_side == OrderSide.BUY
        qty = event.last_qty.as_double() * (1 if buy else -1)
        self.round_trips += self.position * qty < 0
        self.position = round(self.position + qty, 9)
        del self.orders[level]
        nxt = level + 1 if buy else level - 1
        answer = OrderSide.SELL if buy else OrderSide.BUY
        if 0 <= nxt < self.config.levels:
            ahead = self.orders.get(nxt)
            if (
                ahead is not None
                and self.side_of[ahead] == event.order_side
                and self.cache.order(ahead).is_open
            ):
                self.deferred[nxt] = answer
            else:
                # Se envía ya. El exchange simulado la procesa al acabar la barra y la rechaza
                # si cruza con el cierre; entonces queda pendiente (`on_order_rejected`).
                self.submit(nxt, answer)
        late = self.deferred.pop(level, None)
        if late is not None:
            self.submit(level, late)

    def on_order_rejected(self, event: OrderRejected) -> None:
        """Reintenta la orden que el exchange rechazó por post-only; cualquier otro rechazo para.

        Solo el post-only es esperable (el precio ya estaba al otro lado del nivel). Otro motivo
        es un fallo que no se debe tapar reintentando.
        """
        level = self.forget(event.client_order_id)
        if level is None:
            return
        if event.due_post_only:
            self.pending[level] = self.side_of[event.client_order_id]
        else:
            self.fail(event.ts_event, f"{ORDER_REJECTED}: {event.reason}")

    def on_order_denied(self, event: OrderDenied) -> None:
        """Para el grid: el control de riesgo de Nautilus rechazó una orden antes de enviarla."""
        if self.forget(event.client_order_id) is not None:
            self.fail(event.ts_event, f"{ORDER_DENIED}: {event.reason}")

    def on_order_canceled(self, event: OrderCanceled) -> None:
        """Libera el nivel de una orden cancelada; si no la canceló el stop, la reintenta.

        Si una respuesta esperaba a que esa orden se llenara (`deferred`), el nivel ya está libre
        y se pone la respuesta en su lugar.
        """
        level = self.forget(event.client_order_id)
        if level is None or self.stopped_at is not None:
            return
        late = self.deferred.pop(level, None)
        if late is not None:
            self.submit(level, late)
        else:
            self.pending[level] = self.side_of[event.client_order_id]

    def forget(self, order_id: ClientOrderId) -> int | None:
        """Quita una orden muerta de su nivel y devuelve el nivel (None si no lo ocupaba)."""
        level = self.level_of.get(order_id)
        if level is None or self.orders.get(level) != order_id:
            return None
        del self.orders[level]
        return level

    def fail(self, ts: int, reason: str) -> None:
        """Registra el error, lo deja en las métricas y para el grid."""
        self.log.error(f"GridNeutral stops: {reason}")
        self.stop_grid(ts, reason)

    def stop_grid(self, ts: int, reason: str = OUT_OF_RANGE) -> None:
        """Cancela todo y cierra la posición a mercado (el precio salió del rango, o un fallo).

        Ya parado no hace nada: el primer motivo y su hora no se pisan.
        """
        if self.stopped_at is not None:
            return
        self.stopped_at = ts
        self.stop_reason = reason
        self.pending.clear()
        self.deferred.clear()
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_stop(self) -> None:
        """Al acabar los datos, cancela y cierra como en un stop."""
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def report_metrics(self) -> dict:
        """Devuelve las métricas propias del grid para el almacén de resultados."""
        return {
            "grid_lower": self.config.lower,
            "grid_upper": self.config.upper,
            "grid_levels": self.config.levels,
            "grid_step": self.step,
            "grid_qty": self.qty.as_double() if self.qty is not None else 0.0,
            "grid_fills": self.fills,
            "grid_round_trips": self.round_trips,
            "grid_stopped": self.stopped_at is not None,
            "grid_stop_reason": self.stop_reason,
            "grid_stop_ts": (
                pd.Timestamp(self.stopped_at, tz="UTC").isoformat()
                if self.stopped_at is not None
                else None
            ),
        }

    def report_tables(self) -> dict[str, pd.DataFrame]:
        """Devuelve los niveles del grid, para el almacén de resultados.

        Redondeados a su precisión: as_double() deja ruido de coma flotante (58998.899999999994).
        """
        prices = [round(p.as_double(), p.precision) for p in self.prices]
        return {"levels": pd.DataFrame({"level": range(len(prices)), "price": prices})}
