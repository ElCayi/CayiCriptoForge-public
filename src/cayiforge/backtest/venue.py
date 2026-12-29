"""Lo que operar BTC perp en Hyperliquid hace a una cuenta y el simulador de Nautilus no hace.

El BacktestEngine de Nautilus 1.231.0, con una cuenta de margen:
- nunca liquida: la equity puede caer por debajo del margen de mantenimiento, o de cero, y la
  ejecución sigue;
- no comprueba el margen antes de aceptar una orden (el RiskEngine se salta las cuentas de margen:
  "TODO");
- no paga ni cobra funding (FundingRateUpdate son datos para las estrategias, nada más).

`HyperliquidModule` se enchufa al exchange simulado (un SimulationModule de Nautilus) y añade las
tres cosas, más los stops y los takes de Hyperliquid:
- liquidación cuando la equity al peor precio de una barra cae por debajo del margen de
  mantenimiento;
- la comprobación de margen al enviar cada orden: la que abre sin margen se deniega, como la
  rechazaría Hyperliquid (`guard_orders` y `before_risk`, con la regla de `margin.py`); al
  llenarse, la límite que ya no cabe entera se llena en lo que cabe y se cancela el resto
  (`MarginFillModel`, `fill_book`), y el run falla si aun así un fill deja más margen del que la
  cuenta tiene (`check_filled_margin`);
- los stops y los takes, un disparo y una límite de tolerancia: cuándo saltan dentro de la barra, a
  qué precio y cuándo descansan (`walk`, con las cifras de `stops.py`, y `fill_whole_bar`);
- funding sobre la posición abierta (el de Hyperliquid, horario desde el 2023-06-08 y cada 8 h
  antes; y antes de que exista, el proxy de Binance, cada 8 h).

También muestrea la cuenta en cada barra (la curva de equity) y, en cada barra de ejecución, lo
cerca que estuvo la liquidación al peor precio y la excursión de cada ciclo de posición (MAE y
MFE).
"""

import itertools
import math
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Literal, NamedTuple

import pandas as pd
from nautilus_trader.accounting.error import AccountError
from nautilus_trader.backtest.config import SimulationModuleConfig
from nautilus_trader.backtest.engine import SimulatedExchange
from nautilus_trader.backtest.models import FillModel
from nautilus_trader.backtest.modules import SimulationModule
from nautilus_trader.common.component import Logger
from nautilus_trader.core.data import Data
from nautilus_trader.core.message import Command, Event
from nautilus_trader.execution.messages import SubmitOrder
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.currencies import USDC
from nautilus_trader.model.data import Bar, BarType, BookOrder
from nautilus_trader.model.enums import (
    BookType,
    LiquiditySide,
    OrderSide,
    OrderType,
    TimeInForce,
)
from nautilus_trader.model.events import (
    OrderAccepted,
    OrderDenied,
    OrderEvent,
    OrderFilled,
    OrderInitialized,
    OrderPendingCancel,
    OrderRejected,
    OrderSubmitted,
    PositionClosed,
)
from nautilus_trader.model.identifiers import ClientOrderId
from nautilus_trader.model.instruments import CryptoPerpetual, Instrument
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.model.orders import Order
from nautilus_trader.risk.engine import RiskEngine

from cayiforge.backtest import margin, stops
from cayiforge.backtest.config import RunConfig
from cayiforge.backtest.exchange_rules import floor_qty

# La liquidación backstop de Hyperliquid se queda con una posición cuya equity cae por debajo de
# 2/3 del margen de mantenimiento antes de que la liquidación a mercado la cierre.
BACKSTOP = 2 / 3

# Por donde entra al control de riesgo de Nautilus toda orden de una estrategia (`guard_orders`).
RISK_ENDPOINT = "RiskEngine.execute"
# Los tipos de orden que el simulador modela (runner.supported_orders_only) y cuyo margen comprueba.
MARGIN_CHECKED_TYPES = (OrderType.MARKET, OrderType.LIMIT)
# Un stop y un take: un disparo y una límite de tolerancia. Los llena siempre el módulo, nunca el
# motor (`fill_whole_bar`).
TRIGGER_TYPES = (OrderType.STOP_LIMIT, OrderType.LIMIT_IF_TOUCHED)

# Los eventos que Nautilus publica dentro de la propia llamada de la estrategia que envía o cancela.
# Los demás de órdenes y de posición son respuestas del exchange (`HyperliquidModule.note_event`).
OWN_EVENTS = (OrderInitialized, OrderSubmitted, OrderDenied, OrderPendingCancel)
# La prioridad más alta que admite el bus: nadie oye un evento antes.
FIRST = 2**31 - 1

# Lo que un camino de la barra tiene que dejar de menos, en USDC, para valer en vez del del
# motor (`HyperliquidModule.worse_way`). En una barra que cruza una compra y una venta sin que
# nada más cambie, los dos caminos dan la misma equity salvo el ruido de la coma flotante, y
# elegir por ese ruido cambiaría el orden en que la estrategia ve sus fills.
TIE = 0.01

# Un pago del calendario de funding: (ts_ns, tasa por pago, horas que cubre, proxy).
type FundingPayment = tuple[int, float, float, bool]

# Cuánto se supone que se desliza un stop al recorrer una barra (`HyperliquidModule.worse_way`): lo
# que dice `stops.slippage`; lo mismo, pero lleno justo en su límite si pasa de su tolerancia; lo
# mínimo; o hasta su precio de liquidación, si no llegaría antes.
type StopFill = Literal["model", "at-its-limit", "at-its-trigger", "at-the-liquidation"]


class RefusedStop(NamedTuple):
    """Un stop que no se aceptó, y qué decirle a quien lo envió (`HyperliquidModule.left_naked`)."""

    ts: int
    order: Order
    flat: bool  # si no había posición
    why: str
    fix: str


class Way(NamedTuple):
    """Uno de los dos caminos de una barra, recorrido a mano (`HyperliquidModule.walk`)."""

    # La equity al cierre de la barra o, si la posición se liquida por el camino, tras liquidarla.
    equity: float
    liquidates: bool
    # Lo que se llena de cada límite que el precio alcanza, por el id de la orden (0 si no cabe
    # nada por margen), en el orden en que se llenan; las de más allá de la liquidación no están. Y
    # de cada stop o take que se llena.
    qty: dict[str, float]
    # La MAE de cada posición del camino, hasta donde el precio llegó con ella: por el índice de
    # su ciclo en `HyperliquidModule.cycles`, que el motor abre al llenar.
    maes: dict[int, float]
    # La posición que deja el camino: la que se liquida, o la del cierre de la barra.
    position: margin.Position
    # Los stops y takes que se disparan y se llenan: el precio y lo que se desliza cada BTC, que se
    # cobra aparte (`charge_slippage`).
    fires: dict[str, tuple[float, float]]
    # Los que al dispararse pasaron de su tolerancia: descansan como una límite, a su precio límite.
    rests: list[str]
    # Lo más cerca de su liquidación que estuvo cada posición, por el índice de su ciclo; negativa
    # la que se liquida. Solo en las barras que llena el módulo (`whole_bar`).
    nearest: dict[int, float]


def sim_instrument(data_instrument: Instrument, cfg: RunConfig) -> CryptoPerpetual:
    """Construye el instrumento de los datos con la economía de Hyperliquid.

    Es decir, en USDC y con su lote, comisiones y márgenes. Los precios en USDT (Binance) o USD
    (cotizaciones de Hyperliquid) se toman 1:1 como USDC. Los márgenes son fracciones fijas del
    nocional (StandardMarginModel de Nautilus): inicial = 1 / apalancamiento, mantenimiento = la
    tasa de Hyperliquid para BTC.
    """
    i = data_instrument
    # El lote que acepta Hyperliquid, vengan de donde vengan los datos.
    size = Quantity.from_str(cfg.rules.size_increment)
    return CryptoPerpetual(
        instrument_id=i.id,
        raw_symbol=i.raw_symbol,
        base_currency=i.base_currency,
        quote_currency=USDC,
        settlement_currency=USDC,
        is_inverse=False,
        price_precision=i.price_precision,
        size_precision=size.precision,
        price_increment=i.price_increment,
        size_increment=size,
        margin_init=Decimal(str(1 / cfg.account.leverage)),
        margin_maint=Decimal(str(cfg.rules.maintenance_margin)),
        maker_fee=Decimal(str(cfg.rules.maker_fee)),
        taker_fee=Decimal(str(cfg.rules.taker_fee)),
        ts_event=0,
        ts_init=0,
    )


class MarginFillModel(FillModel):
    """El modelo de llenado del exchange simulado: con qué liquidez se llena cada límite.

    El motor de matching de Nautilus 1.231 pregunta a su modelo de llenado, orden por orden y en
    el instante en que la va a llenar, con qué libro simular el fill
    (`FillModel.get_orderbook_for_fill_simulation`, público y documentado). None es su lógica de
    siempre, que al llenar una límite toma su precio como el de mercado hasta acabar el tick: las
    demás del mismo lado ya no parecen cruzadas y se las salta. Aquí, a una límite que ya
    esperaba (maker) se le da siempre un libro con lo que le queda, a su precio: Nautilus la llena
    igual sin mover ese precio y sigue con la siguiente, y se llenan todas las atravesadas, como
    en Hyperliquid. Si al llenarse ya no cabe entera por margen, el libro solo
    trae lo que cabe y el resto se cancela (`marginCanceled`, `HyperliquidModule.fill_book`). Una
    límite que ya esperaba solo se llena si el precio la atraviesa; tocarla no basta (cola de
    espera, `prob_fill_on_limit` = 0): esa regla se decide antes de consultar el gancho. De la que
    al llegar está en el precio o más allá (taker) decide `HyperliquidModule.arrival_book`. A un
    stop o un take, un libro vacío siempre: los llena el módulo antes de que el motor empiece la
    barra (`HyperliquidModule.fill_whole_bar`). A mercado, la lógica de siempre.
    """

    def __init__(self, module: "HyperliquidModule") -> None:
        super().__init__(prob_fill_on_limit=0.0, prob_slippage=0.0, random_seed=0)
        self.module = module

    def get_orderbook_for_fill_simulation(  # pyright: ignore[reportIncompatibleMethodOverride] (cpdef de Cython)
        self, instrument: Instrument, order: Order, best_bid: Price, best_ask: Price
    ) -> OrderBook | None:
        """Devuelve el libro con que Nautilus llena `order`, o None para su lógica de siempre."""
        if order.order_type in TRIGGER_TYPES:
            return limit_book(instrument, order, instrument.make_qty(0))
        if order.order_type != OrderType.LIMIT:
            return None
        if order.liquidity_side == LiquiditySide.MAKER:
            return self.module.fill_book(order)
        return self.module.arrival_book(order)


def limit_book(
    instrument: Instrument, order: Order, qty: Quantity, price: Price | None = None
) -> OrderBook:
    """Construye un libro con `qty` del lado contrario a `order`, a su precio límite o a `price`.

    Con él, Nautilus llena `order` en `qty` (o en lo que le quede, si es menos) a ese precio. Sin
    `qty`, el libro va vacío.
    """
    book = OrderBook(instrument.id, BookType.L2_MBP)
    if qty.as_double():
        opposite = OrderSide.SELL if order.side == OrderSide.BUY else OrderSide.BUY
        book.add(BookOrder(opposite, order.price if price is None else price, qty, 1), 0, 0)
    return book


class HyperliquidModule(SimulationModule):
    """Funding, deslizamiento, liquidación y curva de equity para un instrumento.

    `funding`: los pagos ordenados por tiempo; una tasa positiva hace pagar a los largos.
    `coarse`: los minutos que dura cada vela que ejecuta un hueco, por su cierre
    (`runner.GapFill.candles`); las demás duran lo que dice `exec_type`.
    """

    def __init__(
        self,
        instrument: Instrument,
        cfg: RunConfig,
        funding: list[FundingPayment],
        exec_type: BarType,
        strategy_type: BarType,
        coarse: dict[int, int] | None = None,
    ) -> None:
        super().__init__(SimulationModuleConfig())
        self.instrument = instrument
        self.exec_type = exec_type  # las barras más finas: precio, funding y liquidación
        self.strategy_type = strategy_type  # la curva de equity se muestrea a sus cierres
        self.sample = False
        self.exec_bar: Bar | None = None  # la última barra de ejecución, hasta que `process` la vea
        # Precio del último fill, en el tiempo, de una orden que ya esperaba al empezar esa barra
        # (una límite atravesada dentro de ella), o None, y su lado (`note_resting_fill`). Solo
        # esos fills cambian la posición dentro de la barra; los de órdenes enviadas en ese
        # instante se llenan a su cierre.
        self.resting_fill_px: float | None = None
        self.resting_fill_side = 0
        self.leverage = cfg.account.leverage
        self.isolated = cfg.account.margin_mode == "isolated"
        self.isolated_floor = cfg.account.isolated_margin
        # Margen aislado de la posición abierta, y la posición y su precio medio según los fills
        # (para repartir el margen sin depender del orden de los eventos de Nautilus).
        self.isolated_margin, self.q, self.avg = 0.0, 0.0, 0.0
        # Los fills que dieron la vuelta a una posición aislada: su margen no está cerrado
        # (`margin.fill`).
        self.turns = margin.Turns()
        self.maint = cfg.rules.maintenance_margin
        self.taker_fee = cfg.rules.taker_fee
        self.maker_fee = cfg.rules.maker_fee
        # El camino elegido de la barra de ejecución en curso, mientras el motor la llena
        # (`worse_way`); None sin límites que la barra atraviese, y al acabar su matching.
        self.way: Way | None = None
        # Las límites que esperaban y que la barra de ejecución en curso atraviesa, y los stops y
        # takes que dispara (`crossed`), tal como estaban antes de su matching.
        self.crossing: list[Order] = []
        # Si entre ellas hay algún stop o take: entonces la barra entera la llena el módulo, y no el
        # motor (`fill_whole_bar`).
        self.whole_bar = False
        # Los stops y takes que ya se dispararon y descansan a su precio límite, y lo que se desliza
        # cada BTC de los que se llenan ahora (`Way.fires`), por el id de la orden.
        self.resting: set[str] = set()
        self.slips: dict[str, float] = {}
        # Lo que las límites de la última barra de ejecución abrieron del lado de la posición de
        # ahora, en BTC, y a qué precio la última: lo que la barra vigila con un stop enviado al
        # verla (`fire_new_stops`).
        self.last_bar: Bar | None = None
        self.opened, self.opened_px = 0.0, 0.0
        # Los stops enviados al ver un fill de esa barra tras el que vino, seguro, lo peor de ella:
        # vigilan la posición entera (`before_risk`).
        self.after_fill: set[str] = set()
        # El saldo y la posición con que esa barra acabó su recorrido, antes de lo que se llene a su
        # cierre (`seen_by_bar`).
        self.at_end = 0.0, margin.Position(0.0, 0.0, 0.0)
        # Los enviados al ver un stop de `fire_new_stops`: son de la barra siguiente.
        self.too_late: set[str] = set()
        # Lo que duran las velas de ejecución, y lo que los stops y takes hicieron en las gruesas.
        self.exec_minutes = int(pd.Timedelta(exec_type.spec.timedelta) / pd.Timedelta("1min"))
        self.coarse = coarse or {}
        self.tally = stops.Tally()
        # Mientras se disparan los stops recién enviados (`fire_new_stops`): su fill es de dentro de
        # la vela, aunque ya se haya visto su cierre.
        self.firing = False
        # Con la foto pedida (`runner.run_engine`): el cierre de la última barra de la estrategia y
        # quién la saca cada vez que se acaba de procesar algo tras ella. Y el de la última vista.
        self.last_close: tuple[int, Callable[[], None]] | None = None
        self.seen_close = 0
        # De la vela en curso, para estimar lo que salió de más (`count_round_trip`): la
        # posición al abrirla, sus fills dentro (lado, cantidad y precio), los stops que cuentan
        # (`is_late`), con su cantidad, cuántos se han estimado ya y cuánto dieron, y lo que
        # cerraron al disparar, frente al cierre.
        self.bar_q = 0.0
        self.bar_fills: list[tuple[int, float, float]] = []
        self.answers: list[tuple[Order, float]] = []
        self.estimated, self.trip = 0, 0.0
        self.answered: dict[int, float] = {}
        # Lo último que se repartió, y a lo que responde lo que la estrategia envíe ahora: una vela
        # externa o un evento del exchange. None fuera de los dos: un reloj, u `on_stop`. Y la vela
        # que el motor acaba de recibir, hasta que se reparte (`note_bar`). Fuera del reparto de una
        # barra (`with_bar`), del motor a los fills de su cierre, todo viene de un reloj: también
        # los eventos de lo que él envió o canceló.
        self.with_bar = False
        self.source: Bar | Event | None = None
        self.arriving: Bar | None = None
        # Para `is_late`: si la estrategia vio algo de dentro de una vela alguna vez, en esta vela y
        # en la de antes; si la posición de ahora la abrió o amplió una límite que esperaba, o vio
        # algo así; lo mismo, en la vela de la estrategia que corre; y los stops enviados desde el
        # `on_bar` de este instante, o al rechazarse uno de ellos.
        self.seen_inside, self.inside, self.inside_before = False, False, False
        self.exposed, self.candle_inside = False, False
        self.clean: set[str] = set()
        self.last_inside = ""  # el último fill de dentro de una vela, para `why_late`
        self.slippage_bps = cfg.venue.slippage_bps
        self.slippage = cfg.venue.slippage_bps / 10_000
        self.funding = funding
        self.next_funding = 0
        self.close = None  # último cierre visto
        self.equity_rows: list[dict] = []
        self.funding_rows: list[dict] = []
        self.fill_rows: list[dict] = []  # cada fill, con el deslizamiento cobrado (0 en límites)
        self.liquidation: dict | None = None
        # Distancia mínima a la liquidación al peor precio desde la última fila de la curva.
        self.worst_since_row = math.nan
        # Un dict por ciclo de posición (de plano a plano), en orden de apertura: `mae`, `mfe` y
        # `liq_distance_worst`.
        self.cycles: list[dict] = []
        # El ciclo, la posición y su precio medio al abrir la barra de ejecución en curso: su MFE
        # depende de si hubo fills dentro de la barra, y se sabe al acabarla (`settle_pending_mfe`).
        self.pending_mfe: tuple[dict, float, float] | None = None
        # Las límites que una barra atravesó de lleno y siguieron abiertas (`count_skipped`).
        self.skipped_limits: set[str] = set()
        # Las órdenes que el motor llenó tras la liquidación (`charge_slippage`).
        self.after_liquidation: set[str] = set()
        self.market_buffer_bps = cfg.venue.market_buffer_bps
        self.risk: RiskEngine | None = None  # el control de riesgo de Nautilus (`guard_orders`)
        # Las órdenes que pasaron la comprobación de margen, en el orden en que se enviaron; las
        # ya cerradas se quitan en `before_risk`, antes de comprobar la siguiente.
        self.sent: list[Order] = []
        # Las que Hyperliquid habría rechazado por margen, con su motivo, y cuántos episodios son:
        # varias seguidas, sin ninguna aceptada entre medias, cuentan como uno.
        self.margin_rejected: dict[str, str] = {}
        self.margin_episodes = 0
        self.rejecting = False  # la última orden comprobada se rechazó: sigue el mismo episodio
        # Las órdenes que entraron por `before_risk`: un fill de otra hace fallar el run.
        self.guarded: set[str] = set()
        # Lo que se canceló por margen al ir a llenarse cada orden (`marginCanceled`, `fill_book`),
        # y las que esperan a que su fill parcial llegue a la estrategia para cancelar el resto.
        self.margin_canceled: dict[str, float] = {}
        self.cancel_after_fill: set[str] = set()
        # Las límites que cruzaban al enviarse (`crosses`): su margen se cuenta como el de las de
        # mercado (`for_margin`). Y las que llegaron al precio sin cruzar: el motor las llenaría en
        # ese mismo instante, y aquí esperan a la barra de ejecución siguiente (`arrival_book`).
        self.taking: set[str] = set()
        self.held: set[str] = set()
        # Lo que hace fallar el run si al acabar un instante sigue así (`end_instant`): la hora del
        # que corre, su fallo si lo hay y los stops que no se aceptaron, con el instante en que
        # cuentan. Los que se enviaron a la vez que su entrada, una límite que aún espera, por el id
        # de ella (`left_naked`). Y si la estrategia dejó alguna límite reduce-only esperando.
        self.instant = 0
        self.fault: Exception | None = None
        self.refused: list[tuple[int, RefusedStop]] = []
        self.too_soon: dict[str, RefusedStop] = {}
        # Por el lado de la orden, el último stop que no se aceptó sin tener posición que cerrar, y
        # que ningún otro ha sustituido aún (`note_unprotected`). Y los lados en que uno más pequeño
        # cubre toda la posición de ahora, pero no la que aquel esperaba.
        self.missing: dict[OrderSide, RefusedStop] = {}
        self.covered: set[OrderSide] = set()
        self.reduce_only_limits = False

    def register_venue(self, exchange: SimulatedExchange) -> None:
        """Se registra en el exchange y se suscribe a los fills y a las barras de ejecución.

        A los fills, para cobrar el deslizamiento y seguir la posición. A las barras, para
        comprobar lo que dejaron las límites llenadas en ellas: llegan aquí antes de que Nautilus
        llene las órdenes que se envíen al verlas (lo hace después, al cierre). Con prioridad
        alta, también antes que a la estrategia, que no decide con una barra que la liquidó. Y a
        los eventos de posición, para cancelar el resto de una orden que solo cupo en parte
        (`cancel_rest`) y los stops y takes de una posición que se cierra (`cancel_orphans`).
        De los de órdenes, también los rechazos de un stop (`note_rejected_stop`).

        Antes que nadie, los eventos de órdenes y de posición (`note_event`); y las velas externas,
        las únicas que el motor recibe como datos (`note_bar`).
        """
        super().register_venue(exchange)
        for topic in ("events.order.*", "events.position.*", "events.fills.*"):
            self.msgbus.subscribe(topic=topic, handler=self.note_event, priority=FIRST)
        self.msgbus.subscribe(topic="events.order.*", handler=self.charge_slippage)
        self.msgbus.subscribe(topic="events.order.*", handler=self.note_rejected_stop)
        self.msgbus.subscribe(
            topic=f"data.bars.{self.exec_type}", handler=self.after_matching, priority=100
        )
        for bar_type in {self.exec_type, self.strategy_type}:
            self.msgbus.subscribe(
                topic=f"data.bars.{bar_type}", handler=self.note_bar, priority=100
            )
        self.msgbus.subscribe(topic="events.position.*", handler=self.cancel_rest)
        self.msgbus.subscribe(topic="events.position.*", handler=self.cancel_orphans)

    def fill_book(self, order: Order) -> OrderBook:
        """Devuelve el libro con que Nautilus llena una límite que esperaba: lo que cabe de ella.

        Hyperliquid comprueba el margen al ir a llenar una límite, y la que ya no cabe entera se
        llena en lo que cabe y se cancela el resto (`marginCanceled`; medido en 173 órdenes de
        cuentas reales, docs/backtest.md). Cuánto cabe lo dice `margin.fitting`, con la cuenta
        que dejaron los fills anteriores. Dentro de una barra, los anteriores en el orden de los
        precios, que es el del camino elegido (`worse_way`) y no siempre el orden en que el
        motor va a por ellas (`note_resting_fill`): lo que cabe de cada límite ya lo calculó el
        camino, y aquí se sirve por el id de la orden, tras hacerle llenar las que el camino
        llena antes (`fill_earlier`; Cayi, m-4 = a, 2026-12-07). Fuera de una barra (una límite
        que el motor llena después, al cierre), con la cuenta de este instante (`served`).
        - Cabe entera: un libro con lo que le queda, a su precio límite.
        - Cabe una parte: un libro con esa parte, hacia abajo al lote. Nautilus la llena en parte,
          y `cancel_rest` cancela el resto cuando la estrategia ya vio el fill.
        - No cabe ni un lote: se cancela aquí y el libro va vacío. Nautilus registra entonces
          "Cannot fill order: no fills from book" (docs/backtest.md): es esto, no un fallo.

        Una reduce-only no se cancela nunca por margen (ninguna de las 173 medidas lo era;
        tampoco se rechaza al enviarla, `before_risk`), pero solo reduce: se llena en lo que
        reduce la posición que hay cuando el precio llega a ella, por el camino o, fuera de una
        barra, en este instante. Si no reduce nada (la posición ya se cerró, o una límite de antes
        le dio la vuelta), se cancela aquí y el libro va vacío: en Hyperliquid, el estado
        `reduceOnlyCanceled`. Nautilus 1.231 solo la recorta al tamaño de la posición, sin mirar
        su lado: dejada a él, tras una vuelta la ampliaría (docs/nautilus-2.md).

        Antes que nada de eso: tras una liquidación, entera (la posición ya no existe y el motor
        no lo sabe, `charge_slippage`). La que llegó al precio sin cruzar no se llena hasta la
        barra siguiente (`arrival_book`). Y en la barra que acaba liquidada por el camino elegido
        (`worse_way`), la que el precio no alcanza antes de la liquidación no se llena, tampoco
        una reduce-only. El libro va vacío y la orden sigue abierta, sin cancelarla: la posición
        ya no existía cuando el precio llegó a ella. Nautilus registra el mismo "Cannot fill
        order".
        """
        leaves = order.leaves_qty
        cid = order.client_order_id.value
        if self.liquidation:
            return limit_book(self.instrument, order, leaves)
        if cid in self.held:
            return limit_book(self.instrument, order, self.instrument.make_qty(0))
        if self.way is not None:
            if self.way.liquidates and cid not in self.way.qty:
                return limit_book(self.instrument, order, self.instrument.make_qty(0))
            if self.way.qty.get(cid):
                self.fill_earlier(cid)
        return limit_book(self.instrument, order, self.served(order))

    def crosses(self, order: Order) -> bool:
        """Dice si una límite que llega ahora se llena como taker: si pasa del último cierre.

        Una compra, por encima; una venta, por debajo. Justo en él, no: el cierre es el último
        precio, no la otra punta del libro, y quizá no encuentre a nadie. La que cruza paga lo
        mismo que una a mercado (`arrival_book`): si esperase, o pagase solo hasta su límite,
        cambiar de tipo de orden saldría más barato (revisor de los stops, M1 y M3). Una post-only
        no cruza nunca: si lo haría, el exchange la rechaza.
        """
        if self.close is None or order.order_type != OrderType.LIMIT or order.is_post_only:
            return False
        close, limit = self.instrument.make_price(self.close).as_decimal(), order.price.as_decimal()
        return limit > close if order.side == OrderSide.BUY else limit < close

    def arrival_book(self, order: Order) -> OrderBook:
        """Devuelve el libro con que Nautilus llena una límite que al llegar está en el precio.

        El motor la da por cruzada con solo alcanzar el cierre; aquí manda `crosses`, con el cierre
        de este instante: el mismo que al enviarla, salvo la que se envió antes de la primera
        barra, que llega con el de esa.
        - Si cruza, se llena entera al cierre, como taker, y `charge_slippage` le cobra
          `slippage_bps` enteros aparte, como a una a mercado, aunque con ellos pase de su
          límite. Con el libro de siempre, Nautilus llenaría un cuarto del volumen de la vela y el
          resto un tick peor.
          A una reduce-only, lo que le sobra se lo quita él al agotar la posición.
        - Si no, el libro va vacío. La IOC se cancela, como en Hyperliquid
          (`iocCancelRejected`), y la GTC se queda esperando como cualquier límite: el motor la
          llenaría como maker en este mismo instante al volver a mirar sus órdenes, y `fill_book`
          no la sirve hasta la barra siguiente (`held`). Nautilus registra "Cannot fill order".
        """
        if self.crosses(order):
            close = self.instrument.make_price(self.close)
            return limit_book(self.instrument, order, order.leaves_qty, close)
        if order.time_in_force == TimeInForce.IOC:
            self.exchange.get_matching_engine(self.instrument.id).cancel_order(order)
        else:
            self.held.add(order.client_order_id.value)
        return limit_book(self.instrument, order, self.instrument.make_qty(0))

    def served(self, order: Order) -> Quantity:
        """Devuelve cuánto se llena de una límite que esperaba, y cancela lo que no (`fill_book`).

        Lo que no cabe ni un lote, o la reduce-only que no reduce nada, se cancela ya; el resto
        de la que solo cabe en parte, cuando la estrategia haya visto su fill (`cancel_rest`). A
        una reduce-only, lo que le sobra se lo quita Nautilus al agotar la posición.

        :raises RuntimeError: si el módulo aún no ha anotado el último fill de Nautilus: el margen
            aislado no sería el de la posición.
        """
        leaves = order.leaves_qty
        cid = order.client_order_id.value
        balance, q, avg = self.state()
        if round(q - self.q, 9):
            raise RuntimeError(
                f"a limit went to fill with a position of {q} in Nautilus and {self.q} in the "
                "module: its margin cannot be checked"
            )
        planned = None if self.way is None else self.way.qty.get(cid)
        if planned is not None:
            qty = self.instrument.make_qty(planned)
        elif order.is_reduce_only:
            qty = self.instrument.make_qty(self.reducing(order, q))
        else:
            qty = self.fitting(order, balance, margin.Position(q, avg, self.isolated_margin))
        self.turns.short += qty < leaves and self.would_turn(order, q)
        if not qty.as_double():
            if not order.is_reduce_only:
                self.margin_canceled[cid] = leaves.as_double()
            self.exchange.get_matching_engine(self.instrument.id).cancel_order(order)
        elif qty < leaves and not order.is_reduce_only:
            self.cancel_after_fill.add(cid)
        return qty

    def fill_earlier(self, cid: str) -> None:
        """Llena las límites que el camino elegido alcanza antes que la orden `cid`.

        El motor no siempre va a por las límites de un tick en el orden de sus precios
        (`note_resting_fill`). Aquí, cuando va a llenar una, se le hace llenar antes las que el
        camino llena antes que ella y siguen abiertas (`apply_fills`, a su precio límite y como
        maker, igual que las llena él): los fills llegan así al módulo y a la estrategia en el
        orden en que el precio pasó por ellas, y la posición, su precio medio y su margen
        aislado son los del camino también si entre dos de ellas se cierra o se da la vuelta
        (Cayi, m-4 = a: en el orden del precio en toda barra). Cuando el motor llega después a
        una de esas, ya está cerrada y la salta. También la llama `fill_down_first`, al acabar
        `pre_process` y antes del primer tick, para las compras de la bajada (RO-1 = b).
        """
        assert self.way is not None  # solo se llama con un camino elegido
        engine = self.exchange.get_matching_engine(self.instrument.id)
        for earlier, planned in self.way.qty.items():
            if earlier == cid:
                return
            order = self.exchange.cache.order(ClientOrderId(earlier))
            if planned and order.is_open:
                held = self.exchange.cache.positions_open(instrument_id=self.instrument.id)
                fill = (order.price, self.served(order))
                engine.apply_fills(
                    order, [fill], LiquiditySide.MAKER, None, held[0] if held else None
                )

    def fill_whole_bar(self) -> None:
        """Llena todo lo que alcanza el camino elegido, en su orden, si la barra dispara algo.

        El motor no sabe llenar un stop de Hyperliquid (ni el precio ni la tolerancia), y lo que
        llenase él iría después: con un stop o un take en la barra, los fills de límites también
        los pone el módulo, antes del primer tick. Las límites, como las sirve `fill_book`: lo que
        cabe, y la que no se llena nada, cancelada.
        """
        assert self.way is not None  # `whole_bar` dice que la barra atraviesa algo
        engine = self.exchange.get_matching_engine(self.instrument.id)
        for cid in self.way.qty:
            order = self.exchange.cache.order(ClientOrderId(cid))
            qty = self.served(order)
            if not qty.as_double():
                continue
            price, side = order.price, LiquiditySide.MAKER
            if cid in self.way.fires:
                price, side = (
                    self.instrument.make_price(self.way.fires[cid][0]),
                    LiquiditySide.TAKER,
                )
            held = self.exchange.cache.positions_open(instrument_id=self.instrument.id)
            engine.apply_fills(order, [(price, qty)], side, None, held[0] if held else None)

    def taken(
        self,
        order: Order,
        ref: float,
        bar: Bar,
        stop_fill: StopFill = "model",
        liq_px: float = math.nan,
    ) -> tuple[float, float, bool]:
        """Calcula a qué precio se llena un stop o un take que se dispara en `ref`.

        Un stop se desliza `stops.slippage`; un take, los `slippage_bps` de cualquier orden taker.
        Si con eso pasa de su precio límite, supera su tolerancia: en Hyperliquid no se llena y
        descansa ahí.

        :param stop_fill: cuánto se desliza el stop (`worse_way`).
        :param liq_px: el precio al que se liquida la posición que cierra; NaN si ninguno.
        :returns: el precio, lo que se desliza cada BTC y si supera la tolerancia.
        """
        side, limit = 1 if order.side == OrderSide.BUY else -1, order.price.as_double()
        if order.order_type == OrderType.STOP_LIMIT:
            low, high = bar.low.as_double(), bar.high.as_double()
            slip, least = (
                stops.slippage(side, ref, *ends, self.slippage_bps)
                for ends in ((low, high), (ref, ref))
            )
            if stop_fill == "at-its-trigger":
                slip = least
            elif stop_fill == "at-the-liquidation" and side * (ref + side * slip - liq_px) > 0:
                slip = max(least, side * (liq_px - ref) * (1 - 1e-9))
        else:
            slip = ref * self.slippage
        missed = side * (ref + side * slip - limit) > 0
        if missed and stop_fill == "at-its-limit":
            px = min(ref, limit) if side > 0 else max(ref, limit)
            return px, abs(px - limit), True
        return ref, slip, missed

    def would_turn(self, order: Order, q: float) -> bool:
        """Dice si `order`, llena entera, daría la vuelta a la posición aislada `q`."""
        side = 1 if order.side == OrderSide.BUY else -1
        opens = not order.is_reduce_only and order.leaves_qty.as_double() > abs(q)
        return self.isolated and q * side < 0 and opens

    def reducing(self, order: Order, q: float) -> float:
        """Devuelve cuánto de lo que le queda a una reduce-only reduce la posición `q`, en BTC.

        Nada si no hay posición o la orden va de su mismo lado; si no, hasta cerrarla.
        """
        side = 1 if order.side == OrderSide.BUY else -1
        return min(order.leaves_qty.as_double(), abs(q)) if q * side < 0 else 0.0

    def fitting(self, order: Order, balance: float, position: margin.Position) -> Quantity:
        """Devuelve cuánto de lo que le queda a `order` cabe por margen al llenarse, en lotes.

        Con la cuenta que se le dé: la de este instante (`fill_book`) o la que dejarían las
        límites anteriores del camino (`walk`). Entera, o hacia abajo al lote.

        :param balance: el saldo de la cuenta, con el margen aislado dentro.
        """
        leaves = order.leaves_qty
        fit = margin.fitting(
            (1 if order.side == OrderSide.BUY else -1) * leaves.as_double(),
            order.price.as_double(),
            balance,
            position,
            self.leverage,
            self.isolated,
            self.isolated_floor,
            self.maker_fee,  # las que esperaban; las que cruzan se llenan enteras (`arrival_book`)
        )
        return leaves if fit >= leaves.as_double() else floor_qty(self.instrument, fit)

    def cancel_rest(self, event: Event) -> None:
        """Cancela el resto de la orden que solo cupo en parte, tras su fill.

        El motor de ejecución de Nautilus 1.231 publica los eventos de posición de un fill después
        del de la orden (docs/nautilus-2.md): al oír el primero, la estrategia ya ha visto el fill
        parcial, y recibe después la cancelación, como en live. Pero la recibe antes que el
        `PositionChanged` del fill, porque este manejador corre antes que el de la estrategia: en
        backtest, `OrderFilled`, `OrderCanceled` y `PositionChanged`; en live, la cancelación
        llega del exchange después, y el `PositionChanged` va antes que ella.

        :raises RuntimeError: si la orden ya no estaba viva: no quedaría resto que cancelar.
        """
        waiting, self.cancel_after_fill = self.cancel_after_fill, set()
        for cid in sorted(waiting):
            order = self.exchange.cache.order(ClientOrderId(cid))
            if order is None or order.is_closed:
                raise RuntimeError(f"{cid} was to be canceled for margin and it is not open")
            self.margin_canceled[cid] = order.leaves_qty.as_double()
            self.exchange.get_matching_engine(self.instrument.id).cancel_order(order)

    def cancel_orphans(self, event: Event) -> None:
        """Cancela los stops y takes que quedan al cerrarse la posición, o al darse la vuelta.

        Hyperliquid lo hace en el mismo milisegundo (medido en 1 191 de 1 193, docs/backtest.md):
        ninguno sobrevive a su posición. Va con el evento de posición y no con el del fill para
        que la estrategia vea antes el fill que lo causó (como `cancel_rest`). Los que la
        estrategia acaba de enviar para una posición nueva aún no han llegado al exchange, y no
        se tocan. Las límites reduce-only se quedan esperando (docs/backtest.md).
        """
        if not isinstance(event, PositionClosed):
            return
        for order in list(self.sent):
            if order.order_type in TRIGGER_TYPES and order.is_open:
                self.exchange.get_matching_engine(self.instrument.id).cancel_order(order)

    def guard_orders(self, risk: RiskEngine) -> None:
        """Se pone delante del control de riesgo de Nautilus, que no comprueba el margen.

        Toda orden que una estrategia envía tal cual entra por el endpoint `RiskEngine.execute`
        del bus de mensajes; desde aquí pasa antes por `before_risk`. Solo cambia ese endpoint
        del bus de este motor: nada de la clase ni de otros motores. Una orden emulada no entra
        por ahí (el emulador la suelta directa al motor de ejecución): si llegara a llenarse, el
        run falla (`charge_slippage`). Es un interno de Nautilus 1.x (docs/nautilus-2.md).
        """
        self.risk = risk
        self.msgbus.deregister(endpoint=RISK_ENDPOINT, handler=risk.execute)
        self.msgbus.register(endpoint=RISK_ENDPOINT, handler=self.before_risk)

    def before_risk(self, command: Command) -> None:
        """Deniega la orden que Hyperliquid rechazaría por margen; las demás siguen su camino.

        La deniega el propio control de riesgo (`_deny_order`), como cualquier otra denegación
        suya: la estrategia recibe un OrderDenied con el texto de Hyperliquid y la orden no llega
        al exchange. Va antes que sus comprobaciones: si la orden falla también alguna de
        ellas, el motivo que queda es el margen. Una orden reduce-only pasa sin comprobar: no
        puede abrir, y Hyperliquid nunca la rechaza por margen (si ya no tiene qué reducir, la
        rechaza el exchange simulado). Tras una liquidación no se comprueba nada: la posición ya
        no existe y el run se está parando.

        :raises NotImplementedError: con una lista de órdenes o una modificación, cuyo margen no
            se comprueba: el run falla en vez de dejarlas pasar.
        """
        assert self.risk is not None  # el endpoint solo llega aquí tras `guard_orders`
        if not isinstance(command, SubmitOrder):
            raise NotImplementedError(
                f"the backtest does not check the margin of a {type(command).__name__}: it only "
                "simulates orders submitted one by one and never modified"
            )
        order = command.order
        self.guarded.add(order.client_order_id.value)
        # Un stop o un take solo reducen: no piden margen, pero la barra los busca en `sent`. Una de
        # otro tipo no se comprueba: el run fallará al acabar (supported_orders_only).
        if order.order_type in TRIGGER_TYPES:
            self.sent.append(order)
            self.tally.used = True
            stop = order.order_type == OrderType.STOP_LIMIT
            self.tally.stopped |= stop
            if stop and self.is_late(command):
                if not self.tally.answers:
                    self.tally.first_answer = self.why_late(command)
                self.tally.answers += 1
                self.answers.append((order, order.quantity.as_double()))
            if self.firing:
                self.too_late.add(order.client_order_id.value)
            if self.exec_bar is not None:
                self.tally.watch(self.exec_bar.ts_init, self.minutes_of(self.exec_bar), stop)
            # Un stop que vende, enviado al ver llenarse una compra: a ella se llega bajando, así
            # que lo más bajo de la barra vino después (y al revés). Al ver otro fill, no se sabe.
            side = 1 if order.side == OrderSide.BUY else -1
            if self.exec_bar is not None and self.resting_fill_side == -side:
                self.after_fill.add(order.client_order_id.value)
        if order.order_type not in MARGIN_CHECKED_TYPES:
            self.risk.execute(command)
            return
        self.sent = [o for o in self.sent if not o.is_closed]
        crosses = self.crosses(order)
        if crosses:
            self.taking.add(order.client_order_id.value)
        checked = self.liquidation is None and not order.is_reduce_only
        if checked and self.lacks_margin(order):
            self.margin_rejected[order.client_order_id.value] = margin.REJECTED
            self.turns.short += self.would_turn(order, self.q)
            if not self.rejecting:
                self.margin_episodes += 1
            self.rejecting = True
            self.risk._deny_order(order, margin.REJECTED)
            return
        self.rejecting = False
        # Una IOC que no cruza se cancela al llegar: ni espera ni le quita margen a la siguiente.
        if crosses or order.time_in_force != TimeInForce.IOC:
            self.sent.append(order)
        waits = order.order_type == OrderType.LIMIT and not crosses
        self.reduce_only_limits |= waits and order.is_reduce_only
        self.risk.execute(command)

    def note_event(self, event: Event) -> None:
        """Apunta el evento del exchange que va a oír la estrategia (`source`).

        No los que salen de su propia llamada (`OWN_EVENTS`): lo que envíe al oírlos lo envía aún
        el manejador que hizo la llamada. Y si pasó dentro de una vela, sea un fill o no (una límite
        que se cancela por margen, p. ej.), que la estrategia ya sabe algo de ella (`is_late`).
        """
        if isinstance(event, OWN_EVENTS):
            return
        self.source = event
        inside = self.exec_bar is not None or self.firing
        if inside:
            self.seen_inside = self.inside = self.candle_inside = True
            self.exposed |= bool(self.q)
        if isinstance(event, OrderFilled) and (
            inside or event.liquidity_side == LiquiditySide.MAKER
        ):
            self.last_inside = (
                f"that of {event.client_order_id} ({event.order_side.name} {event.last_qty} at "
                f"{event.last_px})"
            )

    def note_bar(self, bar: Bar) -> None:
        """Apunta que se reparte una vela externa: lo siguiente es el `on_bar` de la estrategia.

        Solo la que el motor acaba de recibir (`pre_process`), y una vez: una publicada en el bus
        por otro no abre el `on_bar` de nadie.
        """
        if bar is self.arriving:
            self.source, self.arriving = bar, None

    def is_late(self, command: SubmitOrder) -> bool:
        """Dice si un stop pudo salir más tarde que en vivo, y cuenta para `freeze`.

        Un fill de dentro de una vela llega con la hora de su cierre. Lo que la estrategia haga por
        él (el stop, o cancelar una orden y ponerlo al verla cancelada, o al sonar una alarma) sale
        hasta una vela más tarde que en vivo, y lo que el stop se perdió no lo sabe nadie. No se
        listan los rodeos, que siempre queda otro: **cuenta todo stop** que salga con algo así vivo:
        - dentro de una vela, mientras se llena, o antes de empezar a llenarla, al pagar el funding;
        - mientras viva una posición que abrió, amplió o redujo un fill de dentro de una vela, o que
          vio dentro de una cualquier otro evento (`exposed`);
        - tras cualquier otro evento de dentro de la vela, aunque ya no quede posición, y hasta el
          cierre de la vela siguiente, incluido;
        - de un reloj, o en respuesta a lo que un reloj envió o canceló, si alguna vez hubo un
          evento de dentro de una vela, por lejos que quede: no se sabe por qué suena, ni cuándo se
          puso.

        **Salvo** los que en vivo saldrían a la misma hora:
        - desde el `on_bar` de una vela externa, sin ningún evento del exchange por medio;
        - al rechazarse uno de esos, una vez detrás de otra, si dentro de la vela de la estrategia
          no pasó nada. El rechazo llega en ese mismo instante.

        Lo que responde a un fill a mercado, que es al cierre, solo cuenta si hay algo de lo de
        arriba. Cuenta de más, a propósito.
        """
        cid = command.order.client_order_id.value
        source = self.source
        answers_clean = (
            source is not None
            and isinstance(source, OrderRejected)
            and source.client_order_id.value in self.clean
            and not self.candle_inside
        )
        if self.exec_bar is None and (isinstance(source, Bar) or answers_clean):
            self.clean.add(cid)
            return False
        if self.last_bar is None:
            return False
        return (
            self.exec_bar is not None
            or self.exposed
            or self.inside
            or (self.inside_before and command.ts_init <= self.last_bar.ts_init)
            or (source is None and self.with_bar)  # el pago de funding, antes de la vela
            or (self.seen_inside and not self.with_bar)
        )

    def why_late(self, command: SubmitOrder) -> str:
        """Explica por qué cuenta un stop (`is_late`), para que lo diga la negativa de `freeze`."""
        source, when = self.source, pd.Timestamp(command.ts_init, tz="UTC")
        if source is not None and isinstance(source, Event):
            of = source.client_order_id if isinstance(source, OrderEvent) else source.position_id
            where = f"after the {type(source).__name__} of {of}"
            if not self.with_bar:
                where += " (in answer to what a clock alert or timer did)"
        elif self.with_bar:
            where = "before its candle was delivered"
        else:
            where = (
                "with no bar or order event being delivered (a clock alert or timer, the on_bar of "
                "a bar that Nautilus builds itself, or on_stop)"
            )
        inside = (
            f"; the last fill inside a candle was {self.last_inside}" if self.last_inside else ""
        )
        return f"{command.order.client_order_id}, sent at {when} {where}{inside}"

    def lacks_margin(self, order: Order) -> bool:
        """Dice si Hyperliquid rechazaría `order` por margen, con la regla de `margin.fits`.

        Cuenta las órdenes ya enviadas que siguen vivas (`sent`): las límites que esperan y las de
        mercado (o las límites que cruzan) de este mismo instante, que el exchange aún no ha
        llenado y que se llenarán antes (el cierre de un giro): lo que pagarán de comisión y
        deslizamiento ya no cuenta para esta. El precio de referencia es el último cierre de
        ejecución; antes de la primera barra no hay posición, y una límite se comprueba a su
        precio (una a mercado la rechaza el exchange: no hay mercado).

        :raises RuntimeError: si el módulo aún no ha anotado el último fill de Nautilus: el margen
            aislado no sería el de la posición.
        """
        balance, q, avg = self.state()
        if round(q - self.q, 9):
            raise RuntimeError(
                f"an order arrived with a position of {q} in Nautilus and {self.q} in the "
                "module: its margin cannot be checked"
            )
        if self.close is None and order.order_type == OrderType.MARKET:
            return False
        mark = self.close if self.close is not None else order.price.as_double()
        waiting = [self.for_margin(o, mark) for o in self.sent if o.order_type not in TRIGGER_TYPES]
        position = margin.Position(q, avg, self.isolated_margin)
        new = self.for_margin(order, mark)
        market_cost = self.taker_fee + self.slippage
        return not margin.fits(
            new, waiting, balance, position, mark, self.leverage, self.isolated, market_cost
        )

    def for_margin(self, order: Order, mark: float) -> margin.Order:
        """Pasa una orden de Nautilus a la de la regla: lo que le queda por llenar y su precio.

        Una límite que espera, a su precio; una a mercado, a `mark` con el colchón de envío. La
        límite que entra ya (cruza, o es IOC), al mayor entre su precio y `mark`, y por delante de
        las que esperan, como las de mercado. Y si es reduce-only (los cierres de
        `close_all_positions`).
        """
        qty = order.leaves_qty.as_double() * (1 if order.side == OrderSide.BUY else -1)
        reduce_only = order.is_reduce_only
        if order.order_type == OrderType.MARKET:
            price = margin.market_price(mark, self.market_buffer_bps)
            return margin.Order(qty, price, market=True, reduce_only=reduce_only)
        limit = order.price.as_double()
        if order.time_in_force == TimeInForce.IOC or order.client_order_id.value in self.taking:
            return margin.Order(qty, max(limit, mark), market=True, reduce_only=reduce_only)
        return margin.Order(qty, limit, reduce_only=reduce_only)

    def charge_slippage(self, event: Event) -> None:
        """Anota cada fill y cobra el deslizamiento de los taker: a mercado y límites que cruzan.

        `slippage_bps` peor que el precio de Nautilus, cargado a la cuenta como un coste: el mismo
        dinero que el precio peor, salvo la comisión sobre la diferencia (4,5 pb de 1,5 pb:
        despreciable). Un stop o un take, lo que calculó el camino (`slips`). Las límites que
        esperaban (maker) no deslizan, pero se anotan igual: el reparto del deslizamiento entre
        posiciones necesita todos los fills.

        :raises RuntimeError: con el fill de una orden que no entró por `before_risk`: su margen
            no se comprobó (una orden emulada, que Nautilus suelta directa al exchange, o el
            envoltorio sin poner).
        """
        if not isinstance(event, OrderFilled):
            return
        if event.client_order_id.value not in self.guarded:
            raise RuntimeError(
                f"{event.client_order_id} was filled without going through the margin check: "
                "the simulator only fills orders that a strategy submits through the risk "
                "engine (an emulated order, for one, goes around it)"
            )
        if self.liquidation:
            # La posición ya no existe: es el motor, que no lo sabe (runner.fills).
            self.after_liquidation.add(event.client_order_id.value)
            return
        qty, px = event.last_qty.as_double(), event.last_px.as_double()
        cost = qty * px * self.slippage if event.liquidity_side == LiquiditySide.TAKER else 0.0
        if (slip := self.slips.get(event.client_order_id.value)) is not None:
            cost = qty * slip
        if cost:
            self.exchange.adjust_account(Money(-cost, USDC))
        side = 1 if event.order_side == OrderSide.BUY else -1
        q0, avg0 = self.q, self.avg
        order = self.exchange.cache.order(event.client_order_id)
        resting = self.exec_bar is not None and order.ts_init < self.exec_bar.ts_init
        if q0:
            # La posición de antes del fill vio seguro su precio. Si el fill fue dentro de la
            # barra, pudo ver también lo peor de ella antes de él. Antes de `track_isolated`: el
            # margen aislado aún es el suyo. En una barra que llena el módulo, no: hasta dónde llegó
            # cada posición lo dice el camino (`after_matching`).
            cycle = self.cycles[-1]
            cycle["mfe"] = max(cycle["mfe"], q0 * (px - avg0))
            if resting and self.exec_bar is not None and not self.whole_bar:
                worst = (self.exec_bar.low if q0 > 0 else self.exec_bar.high).as_double()
                collateral = self.collateral(self.balance_before(event, q0, avg0))
                # En la barra que liquida por el camino, su MAE la anota `after_matching`.
                mae = self.way is None or not self.way.liquidates
                self.record_adverse(cycle, collateral, q0, avg0, worst, mae)
        costs = event.commission.as_double() + cost
        if order.order_type in TRIGGER_TYPES and self.last_bar is not None:
            pnl = min(qty, abs(q0)) * (px - avg0) * (1 if q0 > 0 else -1) - costs
            stop, minutes = order.order_type == OrderType.STOP_LIMIT, self.minutes_of(self.last_bar)
            self.tally.fill(order.client_order_id.value, stop, minutes, pnl)
        self.track_isolated(side * qty, px, costs, cost)
        if self.isolated and q0 * self.q < 0:
            new = margin.Position(self.q, self.avg, self.isolated_margin)
            fee, balance = event.commission.as_double() * abs(self.q) / qty, self.state()[0]
            # La recortada ya la contó `served`.
            trimmed = event.client_order_id.value in self.cancel_after_fill
            free = math.inf if trimmed else balance - self.isolated_margin
            self.turns.fill(new, px, fee, free, self.maint)
        if abs(self.q) > abs(q0) or q0 * self.q < 0:  # el fill abrió
            self.check_filled_margin(event, costs)
        if self.q and (not q0 or q0 * self.q < 0):  # abre un ciclo, o le da la vuelta
            self.cycles.append(dict(mae=0.0, mfe=0.0, liq_distance_worst=math.nan))
        if q0 * self.q < 0 or (q0 and not self.q):
            self.note_unprotected(q0, event.ts_event)
        if q0 * self.q <= 0:  # se cerró, se abrió o se dio la vuelta: lo de antes ya no está
            q0, self.opened, self.exposed = 0.0, 0.0, False
        self.exposed |= abs(self.q) > abs(q0) and event.liquidity_side == LiquiditySide.MAKER
        if resting:
            self.note_resting_fill(side, px)
            self.bar_fills.append((side, qty, px))
            if abs(self.q) > abs(q0):
                self.opened, self.opened_px = self.opened + abs(self.q) - abs(q0), px
        self.fill_rows.append(
            dict(ts=event.ts_event, trade_id=str(event.trade_id), side=side, qty=qty, slippage=cost)
        )

    def note_resting_fill(self, side: int, px: float) -> None:
        """Anota el precio del último fill de la barra en el tiempo, que acota su liquidación.

        Nautilus recorre la barra en ticks (apertura, máximo, mínimo, cierre): las compras se
        llenan al bajar y las ventas al subir, así que los fills de un mismo lado seguidos son de
        un mismo movimiento, y el último en el tiempo es el más bajo (compras) o el más alto
        (ventas). El motor no siempre va a por ellos en ese orden: cerca de un precio en que se
        desborda su clave de orden, va antes a por el de más abajo (docs/backtest.md, "Órdenes
        límite y grid"). `fill_earlier` hace que lleguen aquí en el orden de los precios; por si
        no (sin él, llegaban invertidos), se queda con el extremo de los seguidos de un lado y
        no con el último entregado: es el precio en que Hyperliquid habría completado la
        posición. En una barra que llena el módulo llegan ya en el orden del camino, y un stop
        vende al bajar: vale el último.

        :param side: 1 si el fill compra, −1 si vende.
        """
        last = self.resting_fill_px
        if last is not None and side == self.resting_fill_side and not self.whole_bar:
            px = min(px, last) if side > 0 else max(px, last)
        self.resting_fill_px, self.resting_fill_side = px, side

    def check_filled_margin(self, event: OrderFilled, costs: float) -> None:
        """Falla si un fill que abre deja más margen del que la cuenta tiene.

        Es el invariante de la regla de margen: en isolated, el margen aislado no pasa del saldo;
        en cross, el margen inicial de la posición, al precio del fill, no pasa de la equity. Los
        costes del propio fill (`costs`) no cuentan, como al enviar la orden. Es la red: una
        límite que al ir a llenarse ya no cabe se llena en lo que cabe (`fill_book`, con la misma
        cuenta), así que con una que esperaba no debería saltar. Una orden a mercado, o una límite
        que cruza, se llena en el instante en que se envía: si salta con ella, es que la
        comprobación al enviar no la vio (el mínimo de `isolated_margin`, o esa comprobación
        apagada o rota).

        :raises RuntimeError: si no cabe.
        """
        balance, q, avg = self.state()
        px = event.last_px.as_double()
        if self.isolated:
            needed, have, what = self.isolated_margin, balance, "isolated margin"
        else:
            needed = margin.initial_margin(q, px, self.leverage)
            have, what = balance + costs + q * (px - avg), "initial margin"
        if needed > have + margin.TOLERANCE * max(1.0, abs(have)):
            why = (
                "Hyperliquid would have rejected that order for insufficient margin, and the "
                "check at submission did not see it"
                if event.liquidity_side == LiquiditySide.TAKER
                else "the simulator should have filled only what fit and canceled the rest "
                "(marginCanceled), as Hyperliquid does"
            )
            raise RuntimeError(
                f"the fill of {event.client_order_id} left {needed:.2f} USDC of {what} and the "
                f"account has {have:.2f}: {why}"
            )

    def balance_before(self, event: OrderFilled, q0: float, avg0: float) -> float:
        """Calcula el balance de justo antes de `event`, que Nautilus ya ha aplicado a la cuenta.

        El fill no cambia la equity a su precio salvo por la comisión: balance antes + q0 · (px −
        avg0) = balance después + q1 · (px − avg1) + comisión.
        """
        balance, q1, avg1 = self.state()
        px = event.last_px.as_double()
        return balance + event.commission.as_double() + q1 * (px - avg1) - q0 * (px - avg0)

    def track_isolated(self, qty: float, px: float, costs: float, slippage: float) -> None:
        """Actualiza la posición y su margen aislado con un fill de `qty` (con signo) a `px`.

        Las reglas, en `margin.fill`; `costs` son la comisión y el deslizamiento del fill, y
        `slippage`, solo el deslizamiento.
        """
        before = margin.Position(self.q, self.avg, self.isolated_margin)
        after = margin.fill(before, qty, px, self.leverage, self.isolated_floor, costs, slippage)
        self.q, self.avg, self.isolated_margin = after.qty, after.avg_px, after.isolated_margin

    def check_tracking(self) -> None:
        """Falla si la posición que sigue el módulo fill a fill no es la de Nautilus.

        El margen aislado se calcula con ella; si divergieran, la liquidación en isolated se
        vigilaría sobre una posición que no existe.

        :raises RuntimeError: si la cantidad o el precio medio no coinciden.
        """
        _, q, avg = self.state()
        same_q = round(q - self.q, 9) == 0
        if not same_q or (q and not math.isclose(avg, self.avg, rel_tol=1e-9)):
            raise RuntimeError(
                f"the module tracks a position of {self.q} at {self.avg} and Nautilus has {q} at "
                f"{avg}: the isolated margin would not be reliable"
            )

    def collateral(self, balance: float) -> float:
        """Devuelve lo que respalda la posición: el margen aislado o, en cross, toda la cuenta."""
        return self.isolated_margin if self.isolated else balance

    def state(self) -> tuple[float, float, float]:
        """Devuelve (balance, posición con signo, precio medio de entrada) en este instante."""
        balance = self.exchange.cache.account_for_venue(self.instrument.id.venue).balance_total()
        q, avg = 0.0, 0.0
        for p in self.exchange.cache.positions_open(instrument_id=self.instrument.id):
            q += p.signed_qty
            avg = p.avg_px_open
        return balance.as_double(), q, avg

    def pre_process(self, data: Data) -> None:
        """Cobra el funding vencido y comprueba la liquidación en el rango de la barra.

        Va antes de que el motor de matching vea la barra, con la posición que había al abrir.
        Sin límites que la barra atraviese, se comprueba contra el peor precio. Con alguna, antes
        se recorren a mano los dos caminos posibles, subiendo primero o bajando primero, y vale
        el peor (`worse_way`; Cayi, Inc-13 = b): la posición de la apertura solo se liquida aquí
        si por él no se llena nada antes. Lo que dejen las límites lo comprueba `after_matching`.
        Al final, si el camino baja primero y después vende, se llenan ya las compras de la
        bajada (`fill_down_first`); y si dispara algún stop o take, todo (`fill_whole_bar`).
        """
        if self.liquidation or not isinstance(data, Bar):
            return
        self.end_instant(data.ts_init)
        self.source, self.arriving, self.with_bar = None, data, True
        self.clean.clear()
        self.sample = data.bar_type == self.strategy_type
        self.seen_close = data.ts_init
        if data.bar_type != self.exec_type:
            return
        self.held.clear()  # las límites que esperaban a esta barra ya son como cualquiera
        self.last_bar, self.opened = data, 0.0
        self.after_fill.clear()
        self.too_late.clear()
        self.bar_q, self.bar_fills = self.q, []
        self.inside_before, self.inside = self.inside, False
        self.answers, self.answered, self.estimated, self.trip = [], {}, 0, 0.0
        if self.tally.used and any(o.is_open and o.order_type in TRIGGER_TYPES for o in self.sent):
            self.tally.watch(data.ts_init, self.minutes_of(data))
        self.pay_funding(data.ts_init)
        self.crossing = list(self.crossed(data))
        self.whole_bar = any(o.order_type in TRIGGER_TYPES for o in self.crossing)
        self.way = self.worse_way(data)
        self.check_liquidation(data, fill_px=None)
        self.close = data.close.as_double()
        self.exec_bar = data
        if self.whole_bar and self.way is not None:
            self.slips = {cid: slip for cid, (_, slip) in self.way.fires.items()}
            self.resting.update(self.way.rests)
            self.tally.missed += len(self.way.rests)
            self.fill_whole_bar()
        else:
            self.fill_down_first(data)

    def fill_down_first(self, bar: Bar) -> None:
        """Llena las compras de la bajada si el camino elegido baja primero y después vende.

        El motor va antes a por las ventas, en el tick del máximo, y lee la posición antes de
        pedir el libro (`fill_book`): si las compras se le adelantasen ahí, una venta
        reduce-only de un largo que ellas abren, o al que dan la vuelta desde un corto, la
        cancelaría por no haber posición o la dejaría sin llenar por la que leyó. Llenadas
        aquí, antes de su primer tick, cuando llega a esa venta lee la posición que dejan
        (Cayi, RO-1 = b, 2026-12-11; docs/nautilus-2.md). Con ellas se llenan antes las que la
        apertura saltó, que van delante en el camino. Con `exec_bar` ya puesto: son fills de
        la barra (`charge_slippage`).
        """
        if self.way is None or self.liquidation:
            return
        open_px, bought = bar.open.as_double(), False
        for cid, planned in self.way.qty.items():
            order = self.exchange.cache.order(ClientOrderId(cid))
            price = order.price.as_double()
            if order.side == OrderSide.BUY and price <= open_px:
                bought = bought or bool(planned)
            elif order.side == OrderSide.SELL and price >= open_px:
                if bought:
                    self.fill_earlier(cid)
                return

    def check_liquidation(self, bar: Bar, fill_px: float | None, forced: bool = False) -> None:
        """Liquida si la equity al peor precio de la barra queda bajo el margen de mantenimiento.

        Con un camino elegido (`way`: la posición es la de la apertura y la barra atraviesa
        límites), decide él: solo se liquida aquí si acaba liquidada sin llenar nada antes. Si
        acaba liquidada tras llenar límites, la barra sigue, y la MAE de la posición de la
        apertura no va a `worst`: la anota `after_matching`, hasta donde llegó. Tampoco si la barra
        dispara un stop o un take y la aguanta: pudo cerrarse antes de lo peor, y su MAE y su
        distancia a la liquidación las sabe el camino.

        :param fill_px: si la posición es la que dejaron límites llenadas dentro de la barra, el
            precio de la última; None si es la que había al abrirla.
        :param forced: si el camino ya decidió que se liquida (un stop que llega tarde).
        """
        balance, q, avg = self.state()
        if not q:
            return
        worst = (bar.low if q > 0 else bar.high).as_double()
        cycle = self.cycles[-1]
        collateral = self.collateral(balance)
        if self.way is None:
            liquidates = self.equity_at(worst, collateral, q, avg) < self.margin_at(worst, q)
            liquidates = liquidates or forced
        else:
            liquidates = self.way.liquidates and not any(self.way.qty.values())
        by_way = self.whole_bar and self.way is not None
        if liquidates or not by_way:
            self.record_adverse(cycle, collateral, q, avg, worst, mae=False)
        if liquidates:
            if self.way is not None:  # el stop que llega tarde se llenaría más allá de lo peor
                for distance in self.way.nearest.values():
                    self.record_distance(cycle, distance)
            self.liquidate(bar, balance, q, avg, fill_px)
        if not by_way and (self.way is None or not self.way.liquidates):
            cycle["mae"] = min(cycle["mae"], q * (worst - avg))
        # La favorable (MFE), solo con los precios que la posición vio seguro: tras las límites,
        # la del último fill y el cierre (las órdenes a mercado se llenan en él); antes, se
        # decide al acabar la barra (`settle_pending_mfe`).
        if fill_px is None:
            self.pending_mfe = (cycle, q, avg)
        else:
            close = bar.close.as_double()
            best = max(fill_px, close) if q > 0 else min(fill_px, close)
            cycle["mfe"] = max(cycle["mfe"], q * (best - avg))

    def worse_way(self, bar: Bar) -> Way | None:
        """Elige, de los dos caminos posibles de la barra, el peor; None si no atraviesa límites.

        Del OHLC no se sabe si el precio subió primero o bajó primero, y con límites dentro de
        la barra el resultado depende de ello. Bajando primero, las compras de un largo se
        llenan antes que sus ventas: en cross acercan la liquidación, y la venta que la alejaba
        puede no llegar. Subiendo primero, la venta lo reduce: en cross su liquidación se aleja, y
        en isolated casi no se mueve, pero la compra siguiente pesa más en lo que queda y la aleja
        más. Así puede entrar una compra grande de más abajo, que bajando primero quedaba más allá
        de la liquidación. Aquí se recorren los dos a mano (`walk`), antes de que el motor llene
        nada y también sin posición, y vale el que deja menos equity al cierre de la barra (Cayi,
        Inc-13 = b, 2026-12-07: la forma 2). Bajar primero, solo si deja al menos un céntimo
        menos (`TIE`): en un empate vale el del motor.

        Con el elegido, el motor sirve a cada límite lo que cabe de ella por ese camino
        (`fill_book`), y:
        - si aguanta, la barra es una barra cualquiera: el motor llena todo lo que atraviesa;
        - si acaba liquidada sin llenar nada antes, la liquida `check_liquidation`, ya;
        - si acaba liquidada tras llenar límites, el motor solo llena las que alcanza
          (`fill_book`) y `after_matching` liquida lo que dejan.

        El motor recorre siempre la barra subiendo primero (apertura, máximo, mínimo y cierre:
        docs/nautilus-2.md). Bajar primero llenando los dos lados
        lo repite porque el módulo llena él las compras de la bajada antes de que el motor
        empiece la barra (`fill_down_first`).

        Con stops, lo que se desliza cada uno sale del mínimo de la vela entera, y con el precio
        más despacio puede ser mucho menos. Casi siempre deslizarse más es peor, pero no si con
        ello el stop supera su tolerancia y descansa, ni si la posición se liquida: en isolated una
        liquidación pierde el margen y no más, y las límites de más allá, que habrían perdido más,
        ya no llegan a llenarse. Entonces cada camino se recorre también con los stops llenos justo
        en su límite (revisor de los stops, M5), cerca de su disparo, con lo mínimo, y justo antes
        de liquidarse (los stops, 3d), y vale lo peor.

        Es una previsión, con las mismas funciones puras que el fill. Si los fills de la barra
        no dejan la posición prevista, `after_matching` hace fallar el run (`check_way`).
        """
        if not self.crossing:
            return None
        balance, q, avg = self.state()
        start = margin.Position(q, avg, self.isolated_margin)

        def one(high_first: bool) -> Way:
            def walk(stop_fill: StopFill) -> Way:
                return self.walk(bar, balance, start, self.crossing, high_first, stop_fill)

            worst = walk("model")
            if self.whole_bar and (worst.rests or worst.liquidates):
                for stop_fill in ("at-its-limit", "at-its-trigger", "at-the-liquidation"):
                    way = walk(stop_fill)
                    worst = way if worst.equity - way.equity >= TIE else worst
            return worst

        up, down = one(high_first=True), one(high_first=False)
        return down if up.equity - down.equity >= TIE else up

    def walk(
        self,
        bar: Bar,
        balance: float,
        position: margin.Position,
        orders: list[Order],
        high_first: bool,
        stop_fill: StopFill = "model",
    ) -> Way:
        """Recorre la barra por uno de sus dos caminos, con las límites que atraviesa.

        El precio va del cierre anterior a la apertura, pasando por las límites que saltó (el
        motor las llena en el tick de apertura, a su precio), y luego al máximo y al mínimo, en
        el orden que diga `high_first`, pasando por las de cada tramo de la más cercana a la más
        lejana. Al final, la posición que queda se comprueba contra su peor precio de la barra,
        como hace `after_matching`.

        En cada precio del camino, la posición que se lleva se liquida si su equity ahí queda
        bajo el margen de mantenimiento: la límite de ese precio ya no se llena, ni nada después
        (justo en el precio de liquidación, se llena). Cada límite se suma con la regla del fill
        de verdad: lo que cabe por margen (`fitting`), su margen y su comisión maker
        (`margin.fill`); la reduce-only, hasta la posición. Lo que reduce lleva al saldo su PnL
        realizado.

        Los stops y los takes van en el mismo camino (docs/backtest.md, "Stops y takes"):
        - Cada uno se dispara en su precio, antes que una límite que esté en el mismo: a él le
          basta con tocar. El stop que la apertura saltó, en ella y después de las límites que
          también saltó; el take, en su precio, sin mejora.
        - Reduce lo que quede de la posición y se llena peor que su disparo (`taken`), como taker.
          Si a ese precio la posición ya no llega al mantenimiento, el stop llegó tarde: se
          liquida.
        - El que supera su tolerancia descansa en su límite desde ahí. Se llena, como maker, en el
          primer tramo que vuelva a atravesarla, y solo para esos hay un tramo más: del último
          extremo al cierre.
        - Cuando la posición se cierra o se da la vuelta, los que quedan ya no están.

        :param balance: el saldo de la cuenta al abrir la barra, con el margen aislado dentro.
        :param position: la de la apertura.
        :param stop_fill: cuánto se desliza cada stop (`worse_way`).
        """
        open_px, low, high = bar.open.as_double(), bar.low.as_double(), bar.high.as_double()
        resting = set(self.resting)

        def armed(o: Order) -> bool:  # un stop o un take que aún no se ha disparado
            return o.order_type in TRIGGER_TYPES and o.client_order_id.value not in resting

        def level(o: Order) -> float:  # dónde actúa
            return (o.trigger_price if armed(o) else o.price).as_double()

        def stop(o: Order) -> bool:
            return armed(o) and o.order_type == OrderType.STOP_LIMIT

        def falling(o: Order) -> bool:  # si actúa al bajar el precio
            return (o.side == OrderSide.BUY) != stop(o)

        falls = sorted((o for o in orders if falling(o)), key=lambda o: (-level(o), not armed(o)))
        rises = sorted(
            (o for o in orders if not falling(o)), key=lambda o: (level(o), not armed(o))
        )

        def past(o: Order) -> bool:  # si la apertura la deja atrás; un disparo, también si lo toca
            ahead = open_px - level(o) if falling(o) else level(o) - open_px
            return ahead < 0 or (armed(o) and not ahead)

        jumped = [o for o in (*falls, *rises) if past(o) and not stop(o)]
        late = [o for o in (*falls, *rises) if past(o) and stop(o)]
        up = [*(o for o in rises if not past(o)), high]
        down = [*(o for o in falls if not past(o)), low]
        # La última parada (None) es la comprobación de `after_matching`. Antes, el tramo al cierre.
        back: list[Order | float | None] = [None]
        legs = [jumped, [open_px, *late], *((up, down) if high_first else (down, up)), back]
        # Hacia dónde va cada tramo tras la apertura (True, si sube) y hasta dónde.
        ends = [(True, high), (False, low)] if high_first else [(False, low), (True, high)]
        ends.append((high_first, bar.close.as_double()))
        qty: dict[str, float] = {}
        maes: dict[int, float] = {}
        fires: dict[str, tuple[float, float]] = {}
        rests: list[str] = []
        nearest: dict[int, float] = {}
        cycle, last_fill = len(self.cycles) - 1, None
        same = True  # la posición sigue siendo la de la apertura: sus stops y takes viven
        for i, leg in enumerate(legs):
            for point in leg:
                order = point if isinstance(point, Order) else None
                if order is not None and order.order_type in TRIGGER_TYPES and not same:
                    continue
                if point is None:
                    px = low if position.qty > 0 else high
                else:
                    px = level(point) if isinstance(point, Order) else point
                side = 1 if order is not None and order.side == OrderSide.BUY else -1
                fires_now = order is not None and armed(order)
                slip, missed = 0.0, False
                q0, avg = position.qty, position.avg_px
                collateral = position.isolated_margin if self.isolated else balance
                if order is not None and fires_now:
                    liq_px = self.liq_price(collateral, q0, avg) if q0 else math.nan
                    ref = open_px if i == 1 else px
                    px, slip, missed = self.taken(order, ref, bar, stop_fill, liq_px)
                rest = missed and stop_fill != "at-its-limit"
                # El precio al que se mira la posición: si se llena un stop, lo que cobra de verdad.
                seen = px if rest else px + side * slip
                if q0 and self.whole_bar:
                    distance = distance_to(self.liq_price(collateral, q0, avg), q0, seen)
                    nearest[cycle] = nanmin(nearest.get(cycle, math.nan), distance)
                if q0 and self.equity_at(seen, collateral, q0, avg) < self.margin_at(seen, q0):
                    equity = self.liquidation_terms(bar, balance, position, last_fill)[-1]
                    return Way(equity, True, qty, maes, position, fires, rests, nearest)
                if q0:
                    maes[cycle] = min(maes.get(cycle, 0.0), q0 * (seen - avg))
                if order is None:
                    continue
                cid = order.client_order_id.value
                if rest:  # espera al primer tramo que vuelva a atravesar su límite
                    resting.add(cid)
                    rests.append(cid)
                    limit = order.price.as_double()
                    n = max(i - 1, 0)  # los tramos que quedan; `ends` empieza en `legs[2]`
                    for later, (goes_up, end) in zip(legs[2 + n :], ends[n:], strict=True):
                        if goes_up == (side < 0) and (end - limit) * side < 0:
                            before = [
                                p for p in later
                                if isinstance(p, Order) and (level(p) - limit) * side >= 0
                            ]  # fmt: skip
                            later.insert(len(before), order)
                            break
                    continue
                if order.is_reduce_only:
                    fill = self.reducing(order, q0)
                else:
                    fill = self.fitting(order, balance, position).as_double()
                qty[cid] = fill
                if fires_now:
                    fires[cid] = (px, slip)
                if not fill:
                    continue
                slippage = fill * slip
                costs = fill * px * (self.taker_fee if fires_now else self.maker_fee) + slippage
                if q0 * side < 0:  # lo que reduce realiza su PnL
                    balance -= side * min(fill, abs(q0)) * (px - avg)
                position = margin.fill(
                    position, side * fill, px, self.leverage, self.isolated_floor, costs, slippage
                )
                balance, last_fill = balance - costs, px
                same = same and q0 * position.qty > 0
                if position.qty and q0 * position.qty <= 0:  # abre un ciclo, o le da la vuelta
                    cycle += 1
        equity = balance + position.qty * (bar.close.as_double() - position.avg_px)
        return Way(equity, False, qty, maes, position, fires, rests, nearest)

    def record_adverse(
        self, cycle: dict, collateral: float, q: float, avg: float, worst: float, mae: bool = True
    ) -> None:
        """Anota la distancia a la liquidación de la posición `q` a `worst`, y su MAE.

        Las mismas posiciones y el mismo peor precio que `check_liquidation`, más las que solo
        existieron entre dos fills dentro de la barra: ante la duda, el precio fue a lo peor con
        cada una. Sin `mae`, solo la distancia: la MAE de una posición liquidada va al precio de
        la liquidación (`liquidate`), y en la barra que liquida por el camino, la de las de antes
        va hasta donde llegó cada una por él (`walk`, `after_matching`).
        """
        self.record_distance(cycle, distance_to(self.liq_price(collateral, q, avg), q, worst))
        if mae:
            cycle["mae"] = min(cycle["mae"], q * (worst - avg))

    def record_distance(self, cycle: dict, distance: float) -> None:
        """Anota una distancia a la liquidación, si es la menor, en su ciclo y en la curva."""
        self.worst_since_row = nanmin(self.worst_since_row, distance)
        cycle["liq_distance_worst"] = nanmin(cycle["liq_distance_worst"], distance)

    def after_matching(self, bar: Bar) -> None:
        """Comprueba la posición que dejaron las límites llenadas dentro de la barra de ejecución.

        Llega antes que la barra a la estrategia: la posición es la de tras esas límites, sin las
        órdenes que la estrategia envíe ahora y se llenen al cierre. Contra el rango de la barra,
        suponiendo que el precio fue a lo peor después del fill. Cierra también la MFE pendiente.

        En la barra que acaba liquidada tras llenar límites por el camino elegido
        (`worse_way`), esa comprobación es la que liquida. Antes se anota aquí la MAE de cada
        posición de ese camino, hasta donde llegó con ella (docs/backtest.md, "Por operación"):
        ya existen sus ciclos, y la de la última la completa `liquidate`. Las límites que
        quedaron sin llenar a propósito no cuentan como saltadas. Lo mismo, y la distancia a la
        liquidación, en toda barra que llenó el módulo (`fill_whole_bar`).

        :raises RuntimeError: si los fills no dejaron la posición que preveía el camino
            (`check_way`), o si en esa barra la que dejaron no se liquida: el motor no llenó lo
            previsto, y las demás límites se quedaron sin llenar por nada.
        """
        if self.liquidation or self.exec_bar is None:
            return
        self.exec_bar = None
        way, self.way = self.way, None
        skipped = False
        if way is None or not way.liquidates:
            skipped = self.count_skipped()
        if way is not None and (way.liquidates or self.whole_bar):
            for cycle, mae in way.maes.items():
                self.cycles[cycle]["mae"] = min(self.cycles[cycle]["mae"], mae)
            for cycle, distance in way.nearest.items():
                self.record_distance(self.cycles[cycle], distance)
        if way is not None and not skipped:
            self.check_way(bar, way.position)
        filled = self.resting_fill_px is not None
        if filled:
            forced = self.whole_bar and way is not None and way.liquidates
            self.check_liquidation(bar, fill_px=self.resting_fill_px, forced=forced)
        if way is not None and way.liquidates:
            raise RuntimeError(
                f"the bar at {pd.Timestamp(bar.ts_init, tz='UTC')} was to liquidate the position "
                "left by the limits filled on the way, and it does not: the engine did not fill "
                "what was foreseen"
            )
        self.settle_pending_mfe(bar, filled)
        self.resting_fill_px, self.resting_fill_side = None, 0
        balance, q, avg = self.state()
        self.at_end = balance, margin.Position(q, avg, self.isolated_margin)

    def count_skipped(self) -> bool:
        """Apunta las límites que la barra atravesó de lleno y que siguen abiertas tras ella.

        Solo las que ya esperaban al empezar la barra (`crossing`, que `pre_process` guardó
        antes del matching: el libro se recorre una vez por barra, no dos; revisor de la forma
        2, m-2). Un stop o un take no: el que descansa sigue abierto a propósito. Es un vigía: con
        `MarginFillModel` se llenan todas, como en Hyperliquid, y debe dar siempre 0. Sin él,
        Nautilus 1.231 se salta algunas (docs/backtest.md, "Órdenes límite y grid"). Cuenta también
        las que el motor llena después en el mismo instante, al cierre, cuando la estrategia envía
        órdenes nuevas: la comprobación de liquidación de la barra ya no las vio. Nunca cambian el
        run: `freeze` no congela uno que tenga alguna.

        :returns: si la barra dejó alguna.
        """
        skipped = {
            o.client_order_id.value
            for o in self.crossing
            if o.is_open and o.order_type == OrderType.LIMIT
        }
        self.skipped_limits |= skipped
        return bool(skipped)

    def check_way(self, bar: Bar, foreseen: margin.Position) -> None:
        """Falla si los fills de la barra no dejaron la posición que preveía el camino elegido.

        La cantidad, el precio medio y, en isolated, el margen aislado. El camino se recorre a mano
        antes del matching (`walk`) y el motor lo repite, límite a límite (`fill_book`): si no
        coinciden, la liquidación y el margen de la barra se decidieron sobre una posición que no es
        la que quedó. Con límites atravesadas que siguen abiertas no se mira: eso ya lo cuenta
        `limits_skipped`.

        :raises RuntimeError: si no coinciden.
        """
        same = round(foreseen.qty - self.q, 9) == 0
        if self.q:
            same = same and math.isclose(foreseen.avg_px, self.avg, rel_tol=1e-9)
        if self.isolated:  # Nautilus redondea cada comisión a 8 decimales, y puede haber cientos
            expected, left = foreseen.isolated_margin, self.isolated_margin
            same = same and math.isclose(expected, left, rel_tol=1e-9, abs_tol=1e-5)
        if not same:
            raise RuntimeError(
                f"the bar at {pd.Timestamp(bar.ts_init, tz='UTC')} was to leave a position of "
                f"{foreseen.qty} at {foreseen.avg_px}, with {foreseen.isolated_margin} of isolated "
                f"margin, by the way foreseen, and its fills left {self.q} at {self.avg}, with "
                f"{self.isolated_margin}: the engine did not fill what was foreseen"
            )

    def crossed(self, bar: Bar) -> Iterator[Order]:
        """Da las límites abiertas que ya esperaban al empezar la barra y que esta atravesó.

        De lleno: tocar su precio no basta (`MarginFillModel`). Son las que el motor llena dentro
        de la barra, también las que quedan entre el cierre anterior y una apertura con salto.

        También los stops y takes que dispara (`stops.reached`: a ellos les basta con tocar), y los
        que ya se dispararon y descansan a su precio límite, como cualquier límite.

        En el orden en que se enviaron (`sent`): de dos del mismo lado al mismo precio, el camino
        (`walk`) llena antes la más antigua, como Hyperliquid, y a ella le llega antes el margen.
        """
        low, high = bar.low.as_double(), bar.high.as_double()
        for order in self.sent:
            if not order.is_open or order.ts_init >= bar.ts_init:
                continue
            if order.order_type in TRIGGER_TYPES:
                if order.client_order_id.value not in self.resting:
                    if reaches(order, low, high):
                        yield order
                    continue
            elif order.order_type != OrderType.LIMIT:
                continue
            price = order.price.as_double()
            if (price > low) if order.side == OrderSide.BUY else (price < high):
                yield order

    def settle_pending_mfe(self, bar: Bar, filled: bool) -> None:
        """Anota la MFE de la posición con que abrió la barra, ya acabada.

        Sin fills dentro de la barra, la posición vio su mejor precio (el máximo si es larga); si
        los hubo, puede que no lo viera: cuentan la apertura y, al anotar cada fill, su precio.
        """
        if self.pending_mfe is None:
            return
        cycle, q, avg = self.pending_mfe
        self.pending_mfe = None
        best = bar.open if filled else (bar.high if q > 0 else bar.low)
        cycle["mfe"] = max(cycle["mfe"], q * (best.as_double() - avg))

    def pay_funding(self, until_ns: int) -> None:
        """Paga el funding vencido desde la última barra, con la posición y el cierre previos.

        Pagado o cobrado, va al saldo y al margen aislado de la posición: así lo hace Hyperliquid
        (medido, docs/backtest.md, "Margen").
        """
        while self.next_funding < len(self.funding):
            ts, rate, hours, proxy = self.funding[self.next_funding]
            if ts > until_ns:
                break
            self.next_funding += 1
            _, q, _ = self.state()
            if not q or self.close is None:
                continue
            payment = -q * self.close * rate
            self.exchange.adjust_account(Money(payment, USDC))
            self.isolated_margin += payment
            row = dict(ts=ts, rate=rate, hours=hours, proxy=proxy, position=q, price=self.close)
            self.funding_rows.append(row | {"payment": payment})

    def liquidate(
        self, bar: Bar, balance: float, q: float, avg: float, fill_px: float | None
    ) -> None:
        """Cierra la posición y para la ejecución antes de que nadie vea la barra.

        Lanza AccountError porque es como Nautilus mismo detiene un backtest cuya cuenta ha
        quebrado. Es pesimista: si la barra llegó al precio en que lo que respalda la posición es
        2/3 del margen de mantenimiento, la liquidación backstop se quedó con la posición y con
        ese respaldo: en cross, toda la equity; en isolated, su margen aislado. Si no, la
        liquidación a mercado cerró al precio en que el respaldo iguala el margen (o a la
        apertura, si la barra ya abrió más allá), pagando taker, y al trader le queda el resto.
        Si la posición que se liquida es la que dejaron las límites llenadas dentro de la barra
        (`fill_px`, el precio de la última), se supone que el precio fue después a lo peor; si ya
        quedó bajo el margen con el fill, cierra en `fill_px` o en la apertura, el peor de los dos.
        """
        held = margin.Position(q, avg, self.isolated_margin)
        price, backstop, fee, slippage, equity = self.liquidation_terms(bar, balance, held, fill_px)
        # Más allá del precio de liquidación la posición ya no existía: ahí acaba su MAE.
        cycle = self.cycles[-1]
        cycle["mae"] = min(cycle["mae"], q * (price - avg))
        (position,) = self.exchange.cache.positions_open(instrument_id=self.instrument.id)
        self.liquidation = dict(
            ts=bar.ts_init,
            price=price,
            backstop=backstop,
            after_fills=fill_px is not None,  # los fills de la barra cuentan: fueron antes
            position=q,
            avg_px=avg,
            fee=fee,
            slippage=slippage,
            equity=equity,
            # Las cifras de la propia posición, antes de lo que haga el motor tras la parada.
            # El deslizamiento va aparte, como en todos los demás fills.
            realized_pnl=position.realized_pnl.as_double() + equity - balance + slippage,
            commissions=fee + sum(m.as_double() for m in position.commissions()),
        )
        self.add_row(bar.ts_init, price, equity, 0.0, 0.0, equity)
        kind = "backstop" if backstop else "market"
        when = pd.Timestamp(bar.ts_init, tz="UTC")
        raise AccountError(f"liquidated ({kind}) at {price:.2f}, {when}")

    def liquidation_terms(
        self, bar: Bar, balance: float, position: margin.Position, fill_px: float | None
    ) -> tuple[float, bool, float, float, float]:
        """Calcula cómo se liquida `position` en la barra.

        La regla de `liquidate`, sin tocar nada: también la usa `walk` para comparar caminos.

        Nunca deja más equity que la que había al último precio de antes (`fill_px`, o el cierre
        anterior). En isolated queda lo que no respalda la posición, y con el margen en negativo
        eso es más que el saldo: vale si la posición lo gana (el funding pagado se comió el margen
        de una que va ganando), pero no si no hay de dónde.

        :param balance: el saldo de la cuenta, con el margen aislado dentro.
        :returns: el precio, si es de backstop, la comisión, el deslizamiento y la equity que
            queda en la cuenta.
        """
        q, avg = position.qty, position.avg_px
        worst = (bar.low if q > 0 else bar.high).as_double()
        collateral = position.isolated_margin if self.isolated else balance
        rest = balance - collateral  # lo que no respalda la posición (0 en cross)
        if self.isolated:
            seen = fill_px if fill_px is not None else self.close
            assert seen is not None  # con posición, ya hubo un cierre
            rest = min(rest, self.equity_at(seen, balance, q, avg))
        backstop = self.equity_at(worst, collateral, q, avg) < BACKSTOP * self.margin_at(worst, q)
        level = BACKSTOP if backstop else 1.0
        price = self.liquidation_price(bar, q, avg, collateral, level, fill_px)
        fee = 0.0 if backstop else abs(q) * price * self.taker_fee
        # La liquidación a mercado desliza como cualquier otra orden a mercado.
        slippage = 0.0 if backstop else abs(q) * price * self.slippage
        left = self.equity_at(price, collateral, q, avg) - fee - slippage
        return price, backstop, fee, slippage, rest + (0.0 if backstop else max(0.0, left))

    def liquidation_price(
        self, bar: Bar, q: float, avg: float, collateral: float, level: float, fill_px: float | None
    ) -> float:
        """Calcula el precio al que se cierra la posición liquidada.

        Es el precio en que la equity (`collateral` + q · (precio − avg)) iguala `level` veces el
        margen de mantenimiento (|q| · precio · maint), despejado. Pero no puede ser mejor para el
        trader que la apertura de la barra (si abrió más allá, el precio ya estaba ahí) ni, tras
        un fill dentro de la barra, que `fill_px`.
        """
        price = margin.margin_call_price(collateral, q, avg, self.maint, level)
        bound = bar.open.as_double()
        if fill_px is not None:
            bound = min(fill_px, bound) if q > 0 else max(fill_px, bound)
        return min(price, bound) if q > 0 else max(price, bound)

    def equity_at(self, price: float, balance: float, q: float, avg: float) -> float:
        """Calcula la equity a `price` con la posición `q` abierta a `avg`."""
        return balance + q * (price - avg)

    def margin_at(self, price: float, q: float) -> float:
        """Calcula el margen de mantenimiento de la posición `q` a `price`."""
        return abs(q) * price * self.maint

    def process(self, ts_now: int) -> None:
        """Tras todos los fills de este instante, muestrea la cuenta.

        Antes, los stops que la estrategia acaba de enviar miran lo que quedaba de la barra
        (`fire_new_stops`). Nautilus ya ha llenado al cierre las órdenes enviadas en este
        instante: esa posición no se comprueba contra la barra, que ya no tiene recorrido, sino al
        cierre (`add_row`) y contra la barra siguiente. Lo de dentro de la barra lo comprobó
        `after_matching`.

        Al final va la foto de la última barra, si se pidió (`last_close`): una tras la barra y otra
        tras las alarmas del reloj que Nautilus reparte después de ella: las que suenan en ese
        instante, o alguna de antes que llega tarde (la que puso un fill de otra alarma). Vale la
        última que admita `runner.run_engine`.

        Y antes que nada, si el instante de antes acabó con un fallo de la estrategia, el run falla
        (`end_instant`); cómo acaba este se mira tras los stops recién enviados.

        :raises RuntimeError: si `after_matching` no vio la barra de ejecución.
        """
        self.source = self.arriving = None
        if self.liquidation:
            return
        self.end_instant(ts_now)
        if self.exec_bar is None:
            self.fire_new_stops()
            self.count_round_trip()
            self.source = None
        self.with_bar = False
        if self.sample:  # se acaba de repartir la vela de la estrategia
            self.candle_inside = False
        self.fault = self.left_naked(ts_now) or self.over_the_cap(ts_now)
        self.check_tracking()
        if self.exec_bar is not None:
            raise RuntimeError(f"the module did not see {self.exec_type} after its fills")
        if self.close is None or not self.sample:
            return
        if self.equity_rows and self.equity_rows[-1]["ts"] == ts_now:
            # Varios datos en un mismo instante: vale el último estado, pero lo peor que se vio
            # antes de la fila descartada sigue contando.
            dropped = self.equity_rows.pop()
            self.worst_since_row = nanmin(self.worst_since_row, dropped["liq_distance_worst"])
        balance, q, avg = self.state()
        unrealized = q * (self.close - avg)
        self.add_row(ts_now, self.close, balance + unrealized, q, avg, balance)
        if self.last_close is not None and self.last_close[0] == self.seen_close:
            self.last_close[1]()

    def note_rejected_stop(self, event: Event) -> None:
        """Cuenta el stop o el take que no se acepta y apunta el stop, con su causa y qué hacer.

        Es para `left_naked`. Las causas: no había posición que cerrar al llegar, el precio ya había
        pasado de su disparo ("Invalid TP/SL price" en Hyperliquid) o lo que diga Nautilus (que lo
        deniega, p. ej., con decimales de más). Las dos primeras se saben por la posición y el
        cierre, no por su texto. Tras una liquidación, nada: ya no se opera.

        El que no tenía posición que cerrar queda además en `missing`, para `note_unprotected`,
        hasta que se acepte otro de su mismo lado que cubra lo mismo. Uno más pequeño que cubra toda
        la posición solo vale para ella.
        """
        if not isinstance(event, OrderRejected | OrderDenied | OrderAccepted) or self.liquidation:
            return
        order = self.exchange.cache.order(event.client_order_id)
        if order.order_type not in TRIGGER_TYPES:
            return
        if isinstance(event, OrderAccepted):
            lost = self.missing.get(order.side)
            if order.order_type == OrderType.STOP_LIMIT and lost is not None:
                if order.quantity >= lost.order.quantity:
                    del self.missing[order.side]
                elif order.quantity.as_double() >= abs(self.q):
                    self.covered.add(order.side)
            return
        self.tally.rejected += 1
        if order.order_type != OrderType.STOP_LIMIT:
            return
        passed = False
        if self.close is not None:
            close = self.instrument.make_price(self.close).as_decimal()
            trigger = order.trigger_price.as_decimal()
            passed = close >= trigger if order.side == OrderSide.BUY else close <= trigger
        if isinstance(event, OrderDenied):
            why = f"was denied: {event.reason}"
            fix = "Send its prices and size as the instrument takes them (make_price and make_qty)"
        elif not self.reducing(order, self.q):
            why = "was rejected: there was no position for it to close when it arrived"
            fix = (
                "Send it after its entry: in the same on_bar call if that is a market order, or "
                "from on_bar, once the position is open"
            )
        elif passed:
            why = (
                f"was rejected: the price ({self.close:.2f}) was already past its trigger "
                f"({order.trigger_price})"
            )
            fix = (
                "Close the position at market when its stop is rejected (on_order_rejected), or "
                "check in on_bar, before sending it, that the price has not passed its trigger"
            )
        else:
            why = f"was rejected: {event.reason}"
            fix = "Close the position at market when its stop is rejected (on_order_rejected)"
        stop = RefusedStop(event.ts_event, order, not self.q, why, fix)
        self.refused.append((event.ts_event, stop))
        if not self.reducing(order, self.q):
            self.missing[order.side] = stop

    def note_unprotected(self, q: float, ts: int | None) -> None:
        """Apunta la posición `q` si acabó sin el stop que no se le aceptó: no se congela.

        Es lo que `left_naked` no ve: la que se abre y se cierra entre dos `on_bar`.
        El suyo es el último stop que la habría cerrado y que no se
        aceptó cuando aún no había posición, si desde entonces no se aceptó otro en su lugar: el
        que lo reenvía a tiempo no cuenta, ni el rechazado sin que se abra después ninguna posición.
        No se mira si la estrategia lo pensaba para ella: ante la duda, cuenta. Cada stop cuenta una
        vez.

        :param ts: cuándo se cerró; None si sigue abierta al acabar los datos.
        """
        side = OrderSide.SELL if q > 0 else OrderSide.BUY
        if side in self.covered:
            self.covered.discard(side)
            return
        stop = self.missing.pop(side, None)
        if stop is None:
            return
        if not self.tally.unprotected:
            sent = pd.Timestamp(stop.ts, tz="UTC")
            ended = (
                "was not closed before the run ended"
                if ts is None
                else f"closed at {pd.Timestamp(ts, tz='UTC')}"
            )
            self.tally.first_unprotected = (
                f"the stop {stop.order.client_order_id}, sent at {sent}, {stop.why}; then a "
                f"position of {q:.10g} BTC opened and {ended}, without any stop. {stop.fix}"
            )
        self.tally.unprotected += 1

    def end_instant(self, now: int) -> None:
        """Falla si el instante que acaba dejó la cuenta como el backtest no la sabe contar.

        Una posición con su stop rechazado (`left_naked`) o más límites reduce-only de las que caben
        en ella (`over_the_cap`). Sesión principal, 2026-12-26; docs/backtest.md, "Stops y takes".

        Lo llama lo primero que pasa después: una barra, una alarma del reloj o el fin del run
        (`runner.simulate`). Hasta entonces la estrategia puede arreglarlo: con varias barras a la
        misma hora, con un aviso de esa hora o, al acabar los datos, en su `on_stop`.

        :param now: la hora de lo que empieza, en ns. Una de antes no acaba nada: Nautilus reparte
            tarde alguna alarma.
        """
        if self.liquidation or now <= self.instant:
            return
        if self.fault is not None:
            raise self.fault
        self.instant = now
        self.refused = [(ts, stop) for ts, stop in self.refused if ts >= now]

    def left_naked(self, ts_now: int) -> Exception | None:
        """Da el fallo de una posición abierta sin stop porque el suyo no se aceptó.

        Por lo que sea: en vivo seguiría abierta sin protección, y el
        run parecería el de una estrategia que la tiene. Vale otro stop vivo, sea cual sea su
        cantidad. Lo que la estrategia responde a un stop que saltó recién enviado aún está en
        camino (`fire_new_stops`): vale también un stop, o un cierre a mercado o con una límite que
        cruza, que no ha llegado.

        El que se envía a la vez que una entrada límite se rechaza por no haber posición, y ella se
        llena después: se mira tras el primer `on_bar` de la estrategia con la entrada llena. Antes
        no, porque ahí es donde se pide ponerlo. Desde entonces cuenta en ese instante, que puede
        volver a acabar: con otra barra a la misma hora, o un reloj que suena en ella.

        :returns: el fallo, que dice la causa del rechazo y qué hacer; None si no lo hay.
        """
        if not self.q:
            for (_, stop), entry in itertools.product(self.refused, self.sent):
                if (
                    stop.flat and entry.order_type == OrderType.LIMIT
                    and not entry.is_closed and not entry.is_reduce_only
                    and entry.side != stop.order.side and entry.ts_init == stop.order.ts_init
                ):  # fmt: skip
                    self.too_soon[entry.client_order_id.value] = stop
        if self.sample:
            for cid, stop in list(self.too_soon.items()):
                entry = self.exchange.cache.order(ClientOrderId(cid))
                if entry.filled_qty.as_double():
                    self.refused.append((ts_now, stop))
                if entry.is_closed or entry.filled_qty.as_double():
                    del self.too_soon[cid]
        side = OrderSide.SELL if self.q > 0 else OrderSide.BUY
        refused = [stop for _, stop in self.refused if stop.order.side == side]
        if not self.q or not refused:
            return None
        kinds = (OrderType.STOP_LIMIT, OrderType.MARKET)
        if any(
            o.side == side and not o.is_closed
            and (o.order_type in kinds or o.client_order_id.value in self.taking)
            for o in self.sent
        ):  # fmt: skip
            return None
        stop = refused[-1]
        return RuntimeError(
            f"the stop {stop.order.client_order_id}, sent at "
            f"{pd.Timestamp(stop.ts, tz='UTC')}, {stop.why}, and at "
            f"{pd.Timestamp(ts_now, tz='UTC')} the position of {self.q:.10g} BTC stayed open "
            f"without any stop. {stop.fix}"
        )

    def over_the_cap(self, ts_now: int) -> Exception | None:
        """Da el fallo de unas límites reduce-only en reposo que suman más que la posición abierta.

        Parece que Hyperliquid no lo deja, y qué haría con lo que sobra no está medido ni modelado.
        Sin posición no se mira: ahí se quedan esperando (St-1, sin decidir). Los stops y los takes
        no cuentan: en Hyperliquid pueden ser mayores que la posición.
        """
        if not self.q or not self.reduce_only_limits:
            return None
        side = OrderSide.SELL if self.q > 0 else OrderSide.BUY
        resting = sum(
            o.leaves_qty.as_double()
            for o in self.sent
            if o.is_open and not o.is_pending_cancel
            and o.side == side and o.order_type == OrderType.LIMIT and o.is_reduce_only
        )  # fmt: skip
        if round(resting - abs(self.q), 9) <= 0:
            return None
        return NotImplementedError(
            f"at {pd.Timestamp(ts_now, tz='UTC')} the resting reduce-only limits add up to "
            f"{resting:.10g} BTC, more than the open position ({self.q:.10g} BTC): Hyperliquid "
            "does not seem to allow it, and the simulator does not model what it would do. Cancel "
            "them when the position shrinks and send them again with the new size (they cannot be "
            "modified here), so that they never add up to more than it, or send a take instead "
            "(LIMIT_IF_TOUCHED), which can be larger than the position"
        )

    def fire_new_stops(self) -> None:
        """Dispara los stops recién enviados con lo que la barra recorrió tras los fills de límites.

        En vivo el stop se envía al ver el fill y vigila desde ahí; aquí llega al cierre, y lo que
        la posición cayó dentro de la barra le saldría gratis. Si la barra llega a su disparo:
        - el enviado al ver un fill tras el que vino, seguro, lo peor de la barra (`after_fill`)
          cierra lo que haya, hasta su cantidad (revisor de los pasos 1 a 4, M1);
        - de los demás no se sabe si el precio pasó por ahí antes o después. Solo cierran lo que
          las límites abrieron, suponiendo como `after_matching` que tras el fill el precio fue a
          lo peor (revisor de los stops, B1): en una vuelta, lo del lado nuevo. Lo demás de su
          cantidad espera: mover un stop sobre una posición de antes no lo dispara.
        Sin nada abierto en la barra, ninguno. Un take tampoco: que el precio pasara por él después
        del fill no se sabe.

        El stop cuyo disparo ya pasó al cierre lo rechaza el motor, como Hyperliquid. Así que el
        cierre queda siempre del lado bueno de su límite, y el que supera su tolerancia se llena en
        ella: descansando, el precio la habría vuelto a cruzar, con menos comisión. Pero si el
        precio ya había pasado del disparo al llenarse la límite, en vivo se rechaza y se cierra a
        mercado: se llena ahí, sin mirar su tolerancia (M2).

        Lo que se abrió al cierre (una entrada a mercado, una límite que cruza) la barra no lo vio:
        ni lo cierra ninguno de estos stops ni cuenta para saber si llegan tarde y es una
        liquidación (`seen_by_bar`).

        Lo que la estrategia responda a estos fills llega al exchange en la barra siguiente. Al
        acabar los datos no hay siguiente, y Nautilus lo vacía en este mismo instante: un stop
        de esos (`too_late`) no se dispara con la barra de la que salió, como en un run más largo.
        """
        bar = self.last_bar
        if bar is None or not self.opened:
            return
        new = [
            o for o in self.sent
            if o.is_open and o.order_type == OrderType.STOP_LIMIT and o.ts_init == bar.ts_init
            and o.client_order_id.value not in self.too_late
            and reaches(o, bar.low.as_double(), bar.high.as_double())
        ]  # fmt: skip
        engine = self.exchange.get_matching_engine(self.instrument.id)
        side = -1 if self.q > 0 else 1
        for order in sorted(new, key=lambda o: side * o.trigger_price.as_double()):
            held_balance, held = self.seen_by_bar()
            closes = self.reducing(order, held.qty)
            if order.client_order_id.value not in self.after_fill:
                closes = min(self.opened, closes)
            qty = self.instrument.make_qty(closes)
            if not qty.as_double():
                continue
            # El precio estaba ya en el fill (o en la apertura, si la barra saltó la límite).
            trigger = order.trigger_price.as_double()
            prices = trigger, bar.open.as_double(), self.opened_px
            ref = min(prices) if side < 0 else max(prices)
            px, slip, _ = self.taken(
                order, ref, bar, stop_fill="at-its-limit" if ref == trigger else "model"
            )
            collateral = held.isolated_margin if self.isolated else held_balance
            seen, q0 = px + side * slip, held.qty
            if self.equity_at(seen, collateral, q0, held.avg_px) < self.margin_at(seen, q0):
                liq_price = self.liq_price(collateral, q0, held.avg_px)
                self.record_distance(self.cycles[-1], distance_to(liq_price, q0, seen))
                self.liquidate(bar, *self.state(), fill_px=ref)
            # La posición con que acabó la barra, tras este stop (`seen_by_bar`).
            costs = closes * (px * self.taker_fee + slip)
            left = margin.fill(
                held, side * closes, px, self.leverage, self.isolated_floor, costs, closes * slip
            )
            self.at_end = held_balance - side * closes * (px - held.avg_px) - costs, left
            self.slips[order.client_order_id.value] = slip
            self.tally.watch(bar.ts_init, self.minutes_of(bar), answers=True)
            self.opened = max(self.opened - qty.as_double(), 0.0)
            # Lo que este stop ya le costó a la vela, frente a seguir hasta su cierre.
            close = bar.close.as_double()
            cost = stops.escaped(-side, qty.as_double(), (px, slip), close, self.taker_fee)
            self.answered[-side] = self.answered.get(-side, 0.0) + cost
            price, whole = self.instrument.make_price(px), qty == order.leaves_qty
            (position,) = self.exchange.cache.positions_open(instrument_id=self.instrument.id)
            self.firing = True
            if whole or qty == position.quantity:
                engine.apply_fills(order, [(price, qty)], LiquiditySide.TAKER, None, position)
            else:  # `apply_fills` llenaría el resto un tick peor
                engine.fill_order(order, price, qty, LiquiditySide.TAKER, None, position)
            self.firing = False

    def seen_by_bar(self) -> tuple[float, margin.Position]:
        """Devuelve el saldo y la posición que la última barra de ejecución vio dentro.

        Los de ahora, salvo que la posición haya crecido al cierre: entonces, los que había al
        acabar su recorrido (`at_end`), menos lo que `fire_new_stops` haya cerrado ya.
        """
        balance, q, avg = self.state()
        seen = self.at_end[1].qty
        if q * seen >= 0 and round(abs(q) - abs(seen), 9) > 0:
            return self.at_end
        return balance, margin.Position(q, avg, self.isolated_margin)

    def count_round_trip(self) -> None:
        """Estima lo que la vela ganó de más por no saber en qué orden se movió el precio.

        Solo si abrió y cerró (o redujo) una posición dentro y además llegó al disparo de un stop
        que cuenta como enviado tras uno de esos fills (`is_late`; docs/backtest.md, "Stops y
        takes", "Lo que no cubre"): si el precio pasó antes por él, la ida y vuelta no se cobró.
        También el stop que el motor rechazó al llegar, porque ya no había posición. Por cada lado,
        `stops.escaped` con lo más que pudo haber abierto, el peor precio de esos stops y la mejor
        salida, menos lo que ya cerraron al dispararse (`fire_new_stops`). Puede ser más: no ve los
        stops que la estrategia habría enviado con los precios en el otro orden, ni lo de después.

        Un stop que llega más tarde (el de una alarma) rehace la estimación de su vela, y solo se
        apunta lo que añade: la vela cuenta una vez.
        """
        answers, bar = self.answers, self.last_bar
        if len(answers) == self.estimated or bar is None or self.liquidation:
            return
        self.estimated = len(answers)
        low, high, close = bar.low.as_double(), bar.high.as_double(), bar.close.as_double()
        total = 0.0
        for side in (1, -1):  # la posición, larga o corta; su stop va del otro lado
            closes = OrderSide.SELL if side > 0 else OrderSide.BUY
            reached = [(o, n) for o, n in answers if o.side == closes and reaches(o, low, high)]
            opens = [(qty, px) for s, qty, px in self.bar_fills if s == side]
            exits = [px for s, _, px in self.bar_fills if s != side]
            if not reached or not opens or not exits:
                continue
            held = max(side * self.bar_q + sum(qty for qty, _ in opens), 0.0)
            worst, best = min if side > 0 else max, max if side > 0 else min
            entry = worst(bar.open.as_double(), *(px for _, px in opens))
            exit_px = best(close, *exits)
            costs = []
            for order, _ in reached:
                trigger = order.trigger_price.as_double()
                ref = worst(trigger, entry)
                px, slip, _ = self.taken(
                    order, ref, bar, stop_fill="at-its-limit" if ref == trigger else "model"
                )
                qty = min(sum(n for _, n in reached), held)
                costs.append(stops.escaped(side, qty, (px, slip), exit_px, self.taker_fee))
            total += max(max(costs) - self.answered.get(side, 0.0), 0.0)
        if total - self.trip >= TIE:
            balance, q, avg = self.state()
            self.tally.escape(total - self.trip, balance + q * (close - avg), again=self.trip > 0)
            self.trip = total

    def minutes_of(self, bar: Bar) -> int:
        """Devuelve los minutos que dura una vela de ejecución."""
        return self.coarse.get(bar.ts_init, self.exec_minutes)

    def add_row(
        self, ts: int, price: float, equity: float, q: float, avg: float, balance: float
    ) -> None:
        """Añade una fila a la curva de equity, con el precio de liquidación y las distancias.

        `liq_distance` es lo que tendría que moverse el precio en contra desde `price`, en
        fracción de él; NaN sin posición o si ningún precio positivo la liquidaría.
        `liq_distance_worst` es la menor desde la fila anterior: la de cada barra de ejecución
        a su peor precio (negativa si liquidó) y la de esta fila.
        """
        notional = abs(q) * price
        liq_price = self.liq_price(self.collateral(balance), q, avg)
        liq_distance = distance_to(liq_price, q, price)
        worst, self.worst_since_row = nanmin(self.worst_since_row, liq_distance), math.nan
        row = dict(
            ts=ts,
            price=price,
            position=q,
            avg_px=avg,
            balance=balance,
            equity=equity,
            notional=notional,
            exposure=q * price / equity if equity > 0 else 0.0,  # apalancamiento efectivo con signo
            margin_init=notional / self.leverage,
            margin_maint=notional * self.maint,
            isolated_margin=self.isolated_margin if self.isolated else 0.0,
            liq_price=liq_price,
            liq_distance=liq_distance,
            liq_distance_worst=worst,
        )
        self.equity_rows.append(row)

    def liq_price(self, collateral: float, q: float, avg: float) -> float:
        """Calcula el precio de liquidación de la posición `q` abierta a `avg`.

        NaN sin posición o si ningún precio positivo la liquidaría.
        """
        price = margin.margin_call_price(collateral, q, avg, self.maint) if q else math.nan
        return price if price > 0 else math.nan

    def log_diagnostics(self, logger: Logger) -> None:
        """No registra nada; Nautilus exige implementarlo."""

    def reset(self) -> None:
        """Vuelve al estado inicial cuando Nautilus reinicia el motor."""
        self.next_funding = 0
        self.close = None
        self.equity_rows, self.funding_rows, self.liquidation = [], [], None
        self.fill_rows = []
        self.sample, self.exec_bar, self.resting_fill_px = False, None, None
        self.resting_fill_side = 0
        self.isolated_margin, self.q, self.avg, self.turns = 0.0, 0.0, 0.0, margin.Turns()
        self.worst_since_row, self.cycles, self.pending_mfe = math.nan, [], None
        self.skipped_limits, self.after_liquidation = set(), set()
        self.sent, self.margin_rejected, self.guarded = [], {}, set()
        self.margin_episodes, self.rejecting = 0, False
        self.margin_canceled, self.cancel_after_fill = {}, set()
        self.way, self.crossing = None, []
        self.taking, self.held = set(), set()
        self.whole_bar, self.resting, self.slips = False, set(), {}
        self.last_bar, self.opened, self.opened_px = None, 0.0, 0.0
        self.after_fill, self.tally, self.firing = set(), stops.Tally(), False
        self.at_end, self.too_late = (0.0, margin.Position(0.0, 0.0, 0.0)), set()
        self.bar_q, self.bar_fills, self.answers, self.answered = 0.0, [], [], {}
        self.estimated, self.trip, self.source, self.last_inside = 0, 0.0, None, ""
        self.seen_inside, self.inside, self.inside_before = False, False, False
        self.exposed, self.candle_inside, self.arriving = False, False, None
        self.with_bar = False
        self.clean = set()
        self.instant, self.fault, self.reduce_only_limits = 0, None, False
        self.refused, self.too_soon, self.missing, self.covered = [], {}, {}, set()


def reaches(order: Order, low: float, high: float) -> bool:
    """Dice si un recorrido entre `low` y `high` dispara un stop o un take (`stops.reached`)."""
    side, stop = 1 if order.side == OrderSide.BUY else -1, order.order_type == OrderType.STOP_LIMIT
    return stops.reached(side, stop, order.trigger_price.as_double(), low, high)


def distance_to(liq_price: float, q: float, price: float) -> float:
    """Calcula cuánto tendría que moverse el precio en contra desde `price` para liquidar `q`.

    En fracción de `price`; negativa si a `price` ya liquida, y NaN si `liq_price` lo es.
    """
    return (1 if q > 0 else -1) * (price - liq_price) / price


def nanmin(a: float, b: float) -> float:
    """Devuelve el menor de `a` y `b` sin contar NaN; NaN si los dos lo son."""
    return b if math.isnan(a) else a if math.isnan(b) else min(a, b)
