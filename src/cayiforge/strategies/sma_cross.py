"""Cruce de medias móviles, solo para probar el circuito de backtest: no es una estrategia real.

Largo mientras la SMA rápida está por encima de la lenta; corto (o fuera) mientras está por debajo.
La posición mide `exposure` veces la equity de la cuenta, así que exposure 1 significa nocional =
equity (sin usar apalancamiento). El tamaño se calcula al precio al que Hyperliquid comprueba el
margen de una orden a mercado (el cierre más el colchón de envío, `margin.market_price`, también
al abrir un corto), para que con `exposure` igual al apalancamiento la orden quepa: un 0,5 % menos
que `exposure × equity / cierre`.

Al dar la vuelta envía primero el cierre y, solo cuando se ha llenado, la entrada, con la equity
que queda tras pagarlo: Hyperliquid comprueba la segunda orden cuando la primera ya pagó su
comisión, y una entrada calculada con la equity de antes no cabría. Si le rechazan o deniegan una
orden, o el cierre de un giro no deja plana la posición, no reintenta: se para con su motivo.
"""

import pandas as pd
from nautilus_trader.config import PositiveInt, StrategyConfig
from nautilus_trader.indicators import SimpleMovingAverage
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderDenied, OrderRejected, PositionClosed
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from cayiforge.backtest.exchange_rules import floor_qty
from cayiforge.backtest.margin import market_price

# Códigos de `stop_reason`, como los del grid (metric_help.STOP_REASONS): tras ": " va el motivo
# que da el exchange o Nautilus.
ORDER_REJECTED, ORDER_DENIED = "order rejected", "order denied"
CLOSE_UNFILLED = "close not filled"  # el cierre de un giro no dejó plana la posición


class SmaCrossConfig(StrategyConfig, frozen=True):
    """Parámetros de `SmaCross`: periodos de las medias, en barras, y tamaño de la posición."""

    instrument_id: InstrumentId
    bar_type: BarType
    fast: PositiveInt = 20
    slow: PositiveInt = 50
    exposure: float = 1.0  # nocional / equity de cada posición nueva
    allow_short: bool = True


class SmaCross(Strategy):
    """Sigue el cruce de una media móvil rápida y una lenta.

    :raises ValueError: al construirla, si `fast` no es menor que `slow`.
    """

    def __init__(self, config: SmaCrossConfig) -> None:
        if config.fast >= config.slow:
            raise ValueError(f"fast ({config.fast}) must be less than slow ({config.slow})")
        super().__init__(config)
        self.fast = SimpleMovingAverage(config.fast)
        self.slow = SimpleMovingAverage(config.slow)
        self.instrument = None
        # El giro en curso: el lado de la entrada y el cierre de la barra que lo decidió, desde
        # que se envía el cierre de la posición contraria hasta que se llena.
        self.turn: tuple[OrderSide, float] | None = None
        self.stopped_at: int | None = None
        self.stop_reason: str | None = None

    def on_start(self) -> None:
        """Registra las medias para que Nautilus las actualice con cada barra, y se suscribe."""
        self.instrument = self.cache.instrument(self.config.instrument_id)
        self.register_indicator_for_bars(self.config.bar_type, self.fast)
        self.register_indicator_for_bars(self.config.bar_type, self.slow)
        self.subscribe_bars(self.config.bar_type)

    def on_bar(self, bar: Bar) -> None:
        """Lleva la posición al lado que marcan las medias, cerrando la contraria si la hay.

        Con una posición contraria solo envía el cierre: la entrada sale cuando se llena
        (`on_position_closed`). Si el cierre de la barra anterior no dejó plana la posición, se
        para: no entra tarde, con un precio viejo, ni vuelve a cerrar.
        """
        if self.stopped_at is not None:
            return
        if self.turn is not None:
            self.fail(bar.ts_init, CLOSE_UNFILLED)
            return
        if not self.indicators_initialized():
            return
        iid = self.config.instrument_id
        if self.fast.value > self.slow.value:
            want = OrderSide.BUY
        elif self.fast.value < self.slow.value and self.config.allow_short:
            want = OrderSide.SELL
        else:
            want = None
        long, short = self.portfolio.is_net_long(iid), self.portfolio.is_net_short(iid)
        if (want == OrderSide.BUY and long) or (want == OrderSide.SELL and short):
            return
        close = bar.close.as_double()
        if long or short:
            # Antes de enviar el cierre: su fill puede llegar dentro de la misma llamada.
            self.turn = (want, close) if want is not None else None
            self.close_all_positions(iid)
        elif want is not None:
            self.enter(want, close)

    def on_position_closed(self, event: PositionClosed) -> None:
        """Entra al otro lado en cuanto el cierre de un giro deja plana la posición.

        Con el cierre de la barra que decidió el giro; en el backtest es el mismo instante y el
        mismo precio a que se llenó el cierre.
        """
        if self.turn is None:
            return
        (side, close), self.turn = self.turn, None
        self.enter(side, close)

    def enter(self, side: OrderSide, close: float) -> None:
        """Abre una posición de `side` a mercado, de `exposure` veces la equity.

        Al cierre con su colchón, que es a lo que se comprueba el margen de la orden. Siempre
        desde plano, así que la equity es el saldo: tras un giro, con el cierre ya pagado.
        """
        iid = self.config.instrument_id
        equity = self.portfolio.account(iid.venue).balance_total().as_double()
        qty = floor_qty(self.instrument, self.config.exposure * equity / market_price(close))
        if qty.as_double() > 0:
            self.submit_order(self.order_factory.market(iid, side, qty))

    def on_order_rejected(self, event: OrderRejected) -> None:
        """Se para: el exchange rechazó la orden (en live, por ejemplo, por falta de margen)."""
        self.fail(event.ts_event, f"{ORDER_REJECTED}: {event.reason}")

    def on_order_denied(self, event: OrderDenied) -> None:
        """Se para: la orden se denegó antes de llegar al exchange (en backtest, sin margen)."""
        self.fail(event.ts_event, f"{ORDER_DENIED}: {event.reason}")

    def fail(self, ts: int, reason: str) -> None:
        """Registra el error y deja de operar: una orden rechazada no se reintenta cada barra.

        No envía nada, y olvida el giro en curso: si el cierre llegara a llenarse después, ya no
        dispara la entrada.
        """
        self.log.error(f"SmaCross stops: {reason}")
        self.stopped_at, self.stop_reason, self.turn = ts, reason, None

    def on_stop(self) -> None:
        """Cierra la posición al parar, sin giro pendiente: este cierre no lleva entrada."""
        self.turn = None
        self.close_all_positions(self.config.instrument_id)

    def report_metrics(self) -> dict:
        """Devuelve si se paró, por qué y cuándo, para el almacén de resultados."""
        at = self.stopped_at
        return {
            "strategy_stopped": at is not None,
            "strategy_stop_reason": self.stop_reason,
            "strategy_stop_ts": pd.Timestamp(at, tz="UTC").isoformat() if at is not None else None,
        }
