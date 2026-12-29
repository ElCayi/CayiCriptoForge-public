"""Comprar y mantener: largo desde la primera barra, de `exposure` veces la equity.

Es la referencia que cualquier estrategia tiene que batir, y una posición lo bastante simple para
comprobar el simulador a mano. El tamaño se calcula al precio al que Hyperliquid comprueba el
margen de una orden a mercado (el cierre más el colchón de envío, `margin.market_price`), para que
con `exposure` igual al apalancamiento la orden quepa: compra un 0,5 % menos que `exposure ×
equity / cierre`. Si le rechazan o deniegan una orden, no reintenta: se para con su motivo.
"""

import pandas as pd
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderDenied, OrderRejected
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from cayiforge.backtest.exchange_rules import floor_qty
from cayiforge.backtest.margin import market_price

# Códigos de `stop_reason`, como los del grid (metric_help.STOP_REASONS): tras ": " va el motivo
# que da el exchange o Nautilus.
ORDER_REJECTED, ORDER_DENIED = "order rejected", "order denied"


class HoldConfig(StrategyConfig, frozen=True):
    """Parámetros de `Hold`; `exposure` es el nocional entre la equity."""

    instrument_id: InstrumentId
    bar_type: BarType
    exposure: float = 1.0


class Hold(Strategy):
    """Abre un largo en la primera barra y no lo cierra."""

    def __init__(self, config: HoldConfig) -> None:
        super().__init__(config)
        self.stopped_at: int | None = None
        self.stop_reason: str | None = None

    def on_start(self) -> None:
        """Se suscribe a las barras al arrancar."""
        self.subscribe_bars(self.config.bar_type)

    def on_bar(self, bar: Bar) -> None:
        """Si no hay posición, compra `exposure` veces la equity, al cierre con su colchón."""
        iid = self.config.instrument_id
        if self.stopped_at is not None or not self.portfolio.is_flat(iid):
            return
        equity = self.portfolio.account(iid.venue).balance_total().as_double()
        instrument = self.cache.instrument(iid)
        price = market_price(bar.close.as_double())
        qty = floor_qty(instrument, self.config.exposure * equity / price)
        if qty.as_double() > 0:
            self.submit_order(self.order_factory.market(iid, OrderSide.BUY, qty))

    def on_order_rejected(self, event: OrderRejected) -> None:
        """Se para: el exchange rechazó la orden (en live, por ejemplo, por falta de margen)."""
        self.fail(event.ts_event, f"{ORDER_REJECTED}: {event.reason}")

    def on_order_denied(self, event: OrderDenied) -> None:
        """Se para: la orden se denegó antes de llegar al exchange (en backtest, sin margen)."""
        self.fail(event.ts_event, f"{ORDER_DENIED}: {event.reason}")

    def fail(self, ts: int, reason: str) -> None:
        """Registra el error y deja de operar: una orden rechazada no se reintenta cada barra."""
        self.log.error(f"Hold stops: {reason}")
        self.stopped_at, self.stop_reason = ts, reason

    def report_metrics(self) -> dict:
        """Devuelve si se paró, por qué y cuándo, para el almacén de resultados."""
        at = self.stopped_at
        return {
            "strategy_stopped": at is not None,
            "strategy_stop_reason": self.stop_reason,
            "strategy_stop_ts": pd.Timestamp(at, tz="UTC").isoformat() if at else None,
        }
