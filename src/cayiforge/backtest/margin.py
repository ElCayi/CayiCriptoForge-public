"""La regla de margen de Hyperliquid al abrir, en funciones puras: sin Nautilus y sin estado.

Vale igual en el backtest de hoy (`venue.py`, que la aplica al enviar cada orden), en Nautilus 2.0
y en live, y es la que usan las estrategias para calcular un tamaño que quepa. La decide `fits`;
de dónde sale cada pieza, en docs/backtest.md, "El margen al abrir".

**La regla** (documentación de Hyperliquid, "Margining"):

- Abrir pide **margen inicial** = tamaño × precio / apalancamiento (`initial_margin`). Lo que
  reduce o cierra una posición no pide margen, nunca.
- Una orden que abre se acepta si su margen cabe en **lo libre** (`free`): lo que la cuenta
  tiene, menos el margen de la posición abierta y menos lo que ya reservan las órdenes de su
  mismo lado que esperan. En cross la cuenta vale su equity y la posición usa su nocional /
  apalancamiento; en isolated, lo libre es el saldo que no está en el margen aislado (el sobrante
  de una posición aislada no respalda órdenes nuevas).

**Medido** en su API pública el 2026-11-25:

- Una límite que abre reserva tamaño × **precio límite** / apalancamiento mientras espera.
- La comisión no cuenta.
- **Dar la vuelta:** lo que cierra no pide margen y libera su equity. Una orden (o varias del
  mismo lado) mayor que la posición que reduce se parte: la parte que cierra no pide margen y el
  resto abre, contra toda la equity, porque la posición se cierra entera antes.

**Indicio, no medida al céntimo**:

- Las órdenes que reducen no reservan.
- De las que abren cuenta el lado mayor, max(compras, ventas), no la suma. Aquí sale de comprobar
  cada lado por separado: las compras que abren tienen que caber sin contar las ventas, y al revés.

**Lo que pone el simulador:**

- De las órdenes de un lado se llenan antes las de mercado y luego las límites más cercanas al
  precio: en ese orden se reparten entre cerrar y abrir (`by_fill_order`, `opening`).
- Las órdenes a mercado que ya esperan se llenan antes que la nueva, y esta se comprueba con la
  cuenta que dejan: lo que pagarán de comisión y deslizamiento se resta antes (`market_cost` en
  `fits`). Razonado, no medido: lo medido es que no cuenta la comisión de la propia orden. Sin
  esto, una entrada enviada junto con el cierre de la posición contraria se comprobaría con un
  dinero que el cierre va a gastar.
- El precio de referencia (`mark`) es el último cierre de la barra de ejecución y no el mark de
  Hyperliquid, que aún no tenemos (aproximación).
- **Colchón de envío** (`MARKET_BUFFER_BPS`, supuesto pesimista): las órdenes a mercado se
  comprueban al cierre más el colchón. Nautilus las manda en live como límite IOC a ese precio, y
  no se sabe si Hyperliquid comprueba una IOC a su límite o al mark, así que se toma lo más caro,
  también para las ventas que abren un corto.
- El margen que se añade a mano a una posición aislada (`isolated_margin` de la config) no entra
  en la comprobación.

**Al llenarse** (medido en 173 órdenes de cuentas reales, docs/backtest.md): una límite que ya no
cabe se llena en lo que cabe y el resto se cancela (`marginCanceled`). Cuánto cabe lo dice
`fitting`, con la misma cuenta que el invariante del simulador.

Al final, lo que el simulador lleva de la posición fill a fill y que también usa el aviso del grid
lleno: el margen aislado (`fill`, `filled`) y el precio de liquidación (`margin_call_price`).
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

# El texto con que Hyperliquid rechaza una orden sin margen (su doc, "Error responses").
REJECTED = "Insufficient margin to place order."

# Colchón de envío de las órdenes a mercado, en puntos básicos: Nautilus 1.231 las manda en live
# como límite IOC al 0,5 % del mejor precio (adapters/hyperliquid/execution.py, `slippage_pct`), y
# en la 2.0 será `market_order_slippage_bps`, 50 por defecto. Supuesto pesimista: la orden se
# comprueba, y las estrategias calculan su tamaño, a ese precio.
MARKET_BUFFER_BPS = 50.0

# Holgura relativa al comparar dinero en coma flotante: una orden calculada para caber justa no
# se rechaza por el último bit.
TOLERANCE = 1e-9


@dataclass(frozen=True)
class Position:
    """Una posición: cantidad con signo, precio medio de entrada y su margen aislado.

    `isolated_margin` se sigue siempre, también en cross, donde no respalda nada.
    """

    qty: float = 0.0
    avg_px: float = 0.0
    isolated_margin: float = 0.0


@dataclass(frozen=True)
class Order:
    """Una orden vista por la regla: cantidad con signo y el precio al que pide margen.

    `price` es el límite o, a mercado, el cierre con su colchón (`market_price`). Una
    `reduce_only` solo puede reducir: lo que le sobre no abre ni se llena.
    """

    qty: float  # positiva compra, negativa vende
    price: float
    market: bool = False
    reduce_only: bool = False


def market_price(close: float, buffer_bps: float = MARKET_BUFFER_BPS) -> float:
    """Devuelve el precio al que una orden a mercado pide margen: el cierre más el colchón.

    Siempre hacia arriba, también para una venta: es lo más caro, y lo que se comprueba es
    nocional, no el precio al que se llena.
    """
    return close * (1 + buffer_bps / 10_000)


def initial_margin(qty: float, price: float, leverage: float) -> float:
    """Calcula el margen inicial de abrir `qty` a `price`: nocional / apalancamiento."""
    return abs(qty) * price / leverage


def fits(
    new: Order,
    waiting: Sequence[Order],
    balance: float,
    position: Position,
    mark: float,
    leverage: float,
    isolated: bool,
    market_cost: float = 0.0,
) -> bool:
    """Dice si Hyperliquid aceptaría `new` por margen, con las órdenes que ya esperan.

    Solo mira el lado de `new`: las órdenes del otro lado no le quitan margen (el lado mayor).
    Si nada de `new` abre (solo reduce, contando las de su lado que se llenarían antes), cabe
    siempre. Si abre contra la posición (da la vuelta), la posición se cierra entera antes y lo
    que abre se comprueba contra toda la equity; si no, contra lo libre (`free`).

    Las órdenes a mercado que ya esperan, de cualquier lado, se llenan antes que `new`: lo que
    pagarán (`market_cost` de lo que llenen, a `mark`: `market_fills`) ya no está en la cuenta
    cuando Hyperliquid comprueba `new`, y se resta. En isolated y sin dar la vuelta no se resta:
    lo que abre paga sus costes a la vez del saldo y del margen aislado, y lo libre queda igual; lo
    que cierra una parte suelta más margen de lo que cuesta, y no se cuenta (lo prudente).

    **Si `new` cierra y abre ella sola, en isolated,** sus costes salen enteros del saldo, y no del
    margen de lo que abre (`fill`). Una a mercado se llena en el instante en que se envía, así que
    además de lo de arriba tiene que caber al llenarse: el margen de lo que abre a `mark`, sin el
    colchón de envío, más los costes del fill entero. Son dos condiciones y no una: el colchón y
    los costes a la vez rechazarían vueltas que caben (revisor de la 3f, M1). Si el cierre va en
    otra orden, no hace falta: abre desde plana. Una límite que espera se mira al llenarse, con el
    precio de entonces (`fitting`).

    :param waiting: las órdenes ya enviadas y sin llenar, en el orden en que se enviaron: las
        límites en el libro y las de mercado que aún no se han llenado.
    :param balance: el saldo de la cuenta (lo realizado), con el margen aislado dentro.
    :param mark: el precio de referencia: el último cierre.
    :param market_cost: lo que paga una orden a mercado al llenarse, en fracción de su nocional:
        la comisión taker más el deslizamiento. La comisión de la propia `new` no cuenta.
    """
    side = [o for o in waiting if o.qty * new.qty > 0]
    ordered = by_fill_order([*side, new])
    parts = list(zip(opening(position.qty, ordered), ordered, strict=True))
    # Por identidad: otra orden igual que ya esperaba va delante y puede ser la que reduce.
    opens = next(part for part, o in parts if o is new)
    if not opens:
        return True
    needed = sum(part * o.price for part, o in parts) / leverage
    paid = market_cost * mark * sum(market_fills(position.qty, waiting))
    if position.qty * new.qty < 0:  # da la vuelta
        available = equity(balance - paid, position, mark)
        if isolated and new.market and opens < abs(new.qty):
            filled = opens * mark / leverage + market_cost * mark * abs(new.qty)
            needed = max(needed, filled)
    elif isolated:
        available = free(balance, position, mark, leverage, isolated)
    else:
        available = free(balance - paid, position, mark, leverage, isolated)
    return needed <= available + TOLERANCE * max(1.0, abs(available))


def by_fill_order(orders: Sequence[Order]) -> list[Order]:
    """Ordena las órdenes de un mismo lado como se llenarían.

    Primero las de mercado, en el orden en que llegan; después las límites, de la más cercana al
    precio a la más lejana (las compras, de la más alta a la más baja; las ventas, al revés).
    """
    market = [o for o in orders if o.market]
    limits = [o for o in orders if not o.market]
    return market + sorted(limits, key=lambda o: -o.price if o.qty > 0 else o.price)


def opening(position_qty: float, orders: Sequence[Order]) -> list[float]:
    """Dice qué parte de cada orden abre, tras gastar las anteriores en reducir la posición.

    Todas del mismo lado y en el orden en que se llenarían (`by_fill_order`). Si van del lado
    contrario a la posición, las primeras la reducen hasta agotarla y solo el resto abre; una
    que pasa de lo que queda se parte. Una reduce-only no abre nunca: lo que le sobre se queda
    sin llenar (M-3 del revisor-b de la ronda 19; antes contaba como apertura de las siguientes).
    Redondeado como la posición del simulador, para que el polvo de la coma flotante no haga
    pasar por apertura lo que solo reduce.
    """
    opposed = bool(orders) and position_qty * orders[0].qty < 0
    left = abs(position_qty) if opposed else 0.0
    parts = []
    for order in orders:
        closing = min(abs(order.qty), left)
        left -= closing
        parts.append(0.0 if order.reduce_only else round(abs(order.qty) - closing, 9))
    return parts


def market_fills(position_qty: float, waiting: Sequence[Order]) -> list[float]:
    """Dice cuánto llenará cada orden a mercado que espera, sin signo y en el orden en que llegó.

    Una cualquiera, entera; una reduce-only, solo lo que le quede por reducir a la posición que
    dejan las anteriores (nada si ya está plana o va del mismo lado): el resto lo rechaza el
    exchange, y no paga comisión ni deslizamiento.
    """
    position, out = position_qty, []
    for order in (o for o in waiting if o.market):
        qty = order.qty
        if order.reduce_only:
            qty = math.copysign(min(abs(qty), abs(position)), qty) if position * qty < 0 else 0.0
        position += qty
        out.append(abs(qty))
    return out


def free(balance: float, position: Position, mark: float, leverage: float, isolated: bool) -> float:
    """Calcula lo libre para abrir más del lado de la posición (o sin posición).

    En cross, la equity a `mark` menos el margen inicial de la posición a `mark`. En isolated, el
    saldo que no está en el margen aislado: lo que la posición gane o le sobre no respalda
    órdenes nuevas.
    """
    if isolated:
        return balance - position.isolated_margin
    return equity(balance, position, mark) - initial_margin(position.qty, mark, leverage)


def equity(balance: float, position: Position, mark: float) -> float:
    """Calcula la equity de la cuenta a `mark`: el saldo más el resultado sin realizar."""
    return balance + position.qty * (mark - position.avg_px)


def fitting(
    qty: float,
    px: float,
    balance: float,
    position: Position,
    leverage: float,
    isolated: bool,
    floor: float = 0.0,
    fee: float = 0.0,
) -> float:
    """Calcula cuánto de un fill de `qty` (con signo) a `px` cabe por margen, sin signo.

    Es lo que Hyperliquid llena de una límite que al ir a llenarse ya no cabe entera
    (`marginCanceled`: llena lo que cabe y cancela el resto). La cuenta es la del invariante al
    llenarse (`venue.check_filled_margin`): en cross, el margen inicial de la posición a `px` no
    pasa de la equity a `px`; en isolated, el margen aislado no pasa del saldo. Lo que cierra
    cabe siempre; si da la vuelta, la posición se cierra entera antes y lo que abre va contra
    toda la equity. Los costes del propio fill no cuentan, como al enviarla; salvo al dar la vuelta
    en isolated, donde salen del saldo y no del margen de lo nuevo (`fill`).

    Supuesto sin medir: no cuenta lo que reservan las demás órdenes que esperan (docs/live.md,
    lista de testnet). Llena más que restándolas, y en una caída eso es lo pesimista.

    :param balance: el saldo de la cuenta (lo realizado), con el margen aislado dentro.
    :param floor: el mínimo de margen de una posición aislada nueva (`isolated_margin` de la
        config); si no cabe, de lo que abre no cabe nada.
    :param fee: la comisión del fill, en fracción de su nocional.
    """
    q0 = position.qty
    closing = min(abs(qty), abs(q0)) if q0 * qty < 0 else 0.0
    opening = abs(qty) - closing
    if not opening:
        return abs(qty)
    flips = closing > 0
    if flips:
        available, held = equity(balance, position, px), 0.0
        if isolated:  # el saldo paga además la comisión de todo el fill
            available -= closing * px * fee
    elif isolated:
        available, held = balance - position.isolated_margin, 0.0
    else:
        available, held = equity(balance, position, px), abs(q0)
    if isolated and (flips or not q0) and floor > available:
        return closing
    room = max(available * leverage / px - held, 0.0)
    if isolated and flips and fee:
        room = max(available / (px / leverage + px * fee), 0.0)
        room = min(room, (available - floor) / (px * fee))
    if opening <= room + TOLERANCE * max(1.0, room):
        return abs(qty)
    return closing + room


def fill(
    position: Position,
    qty: float,
    px: float,
    leverage: float,
    floor: float = 0.0,
    costs: float = 0.0,
    slippage: float = 0.0,
) -> Position:
    """Aplica a la posición un fill de `qty` (con signo) a `px`.

    - **Lo que abre** aporta su margen inicial (px · |qty| / leverage), con el mínimo `floor` si
      abre una posición nueva, y paga de él los costes del fill.
    - **Lo que solo cierra una parte** deja al resto (margen − comisión) × lo que queda / lo que
      había. Ni el PnL realizado, gane o pierda, ni el deslizamiento tocan el margen del resto:
      salen con lo cerrado, contra el saldo. Medido en Hyperliquid (docs/backtest.md, "Margen").
    - **Dar la vuelta en un solo fill** suelta el margen de lo cerrado, y lo nuevo nace con su
      margen inicial entero: todos los costes salen del saldo. Es lo que cuadra en 25 de las 44
      vistas en Hyperliquid; en 6, lo nuevo pagó su parte de la comisión (docs/backtest.md,
      "Margen").
    - Al quedar plana no queda margen: lo que hubiera vuelve a la cuenta.

    :param costs: lo que paga el fill: su comisión y su deslizamiento.
    :param slippage: la parte de `costs` que es deslizamiento, que en Hyperliquid va dentro del
        precio y es PnL de lo cerrado.
    """
    q0, avg, isolated = position.qty, position.avg_px, position.isolated_margin
    closing = min(abs(qty), abs(q0)) if q0 * qty < 0 else 0.0
    opening = abs(qty) - closing
    if closing and not opening:
        isolated = (isolated - (costs - slippage)) * (abs(q0) - closing) / abs(q0)
    else:
        new_position = q0 == 0 or closing > 0
        avg = px if new_position else (abs(q0) * avg + opening * px) / (abs(q0) + opening)
        isolated = (0.0 if new_position else isolated) + opening * px / leverage
        if new_position:
            isolated = max(isolated, floor)
        if not closing:
            isolated -= costs
    q = round(q0 + qty, 9)
    return Position(q, avg, isolated if q else 0.0)


def filled(prices: Sequence[float], qty: float, leverage: float, floor: float = 0.0) -> Position:
    """Devuelve la posición que deja llenar una orden de `qty` (con signo) en cada precio.

    En el orden dado y sin costes: lo que quedaría con un lado entero de una rejilla lleno.
    """
    position = Position()
    for px in prices:
        position = fill(position, qty, px, leverage, floor)
    return position


def margin_call_price(
    collateral: float, q: float, avg: float, maint: float, level: float = 1.0
) -> float:
    """Calcula el precio en que el respaldo de la posición iguala `level` veces su margen.

    Despeja `collateral` + q · (precio − avg) = level · |q| · precio · maint, con `maint` el
    margen de mantenimiento como fracción del nocional. Puede salir negativo o cero: entonces
    ningún precio la liquida (un largo sin apalancar).
    """
    side = 1 if q > 0 else -1
    return (q * avg - collateral) / (q * (1 - side * level * maint))


@dataclass
class Turns:
    """Cuenta las vueltas de un solo fill en isolated, y lo que les cambiaría la otra regla.

    En 6 de las 44 vistas en Hyperliquid, la comisión de lo que se abría salió del margen de lo
    nuevo y no del saldo, parece que por no tener saldo libre (inferido; docs/backtest.md,
    "Margen").
    Aquí se estima, con cada vuelta tal como quedó, cuánto margen de menos tendría así y cuánto más
    cerca estaría su liquidación. No cambia nada, ni dice cómo saldría el run con esa regla.
    """

    count: int = 0
    # Lo peor de todas: el margen de menos, en fracción del de la posición nueva, y lo que se
    # acerca su liquidación, en puntos básicos del precio del fill.
    share: float = 0.0
    bps: float = 0.0
    # Las que se rechazaron o se recortaron por margen, o dejaron el saldo libre a cero: donde
    # Hyperliquid pudo hacer otra cosa.
    short: int = 0

    def fill(self, position: Position, px: float, fee: float, free: float, maint: float) -> None:
        """Apunta una vuelta ya hecha.

        :param position: la nueva, con su margen aislado.
        :param fee: la comisión de lo que abre, en USDC.
        :param free: el saldo que queda fuera del margen. Si no llega a `fee`, cuenta como a cero.
        """
        self.count += 1
        side = 1 if position.qty > 0 else -1
        closer = fee / (abs(position.qty) * (1 - side * maint))
        self.share = max(self.share, fee / position.isolated_margin)
        self.bps = max(self.bps, closer / px * 10_000)
        self.short += free < fee

    def metrics(self) -> dict:
        """Devuelve las métricas del run; ninguna si no dio ninguna vuelta, ni se le rechazó."""
        if not self.count and not self.short:
            return {}
        return {
            "isolated_turns": self.count,
            "isolated_turns_margin": self.share,
            "isolated_turns_liq_bps": self.bps,
            "isolated_turns_short": self.short,
        }


def turns_texts(figures: Mapping, liquidated: bool) -> tuple[str | None, str | None]:
    """Escribe las vueltas de un run en isolated, para su aviso y para `freeze`.

    :param figures: las de `Turns.metrics`, del run o de la línea de su resultado en el registro.
    :returns: lo normal y, aparte, los casos en que la otra regla puede mover el resultado: el run
        se liquidó, o alguna vuelta se quedó sin saldo. None lo que no toque.
    """
    n, short = figures.get("isolated_turns"), figures.get("isolated_turns_short")
    if not n:
        if not short:
            return None, None
        return None, (
            f"{short} {'order was' if short == 1 else 'orders were'} rejected or trimmed for "
            "margin that would have closed an isolated position and opened the opposite one in one "
            "fill, and none got through: Hyperliquid trims such an order instead of rejecting it, "
            "so the result can differ. Close with one order and open with another"
        )
    worst = (
        f"{figures['isolated_turns_margin']:.2%} less margin and a liquidation price "
        f"{figures['isolated_turns_liq_bps']:.1f} bps closer"
    )
    normal = (
        f"{n} {'fill' if n == 1 else 'fills'} closed an isolated position and opened the opposite "
        "one at once. The simulator gives the new position its whole initial margin and takes the "
        "costs from the balance. Of 44 such fills seen on Hyperliquid, 21 match that exactly and 4 "
        "do with the mark price; 13 kept a bit more margin, not verified why, and 6 paid the fee "
        "of what they opened from that margin, apparently for lack of free balance (inferred). "
        f"Paid like those 6, the worst turn of this run would have {worst}: an estimate, not the "
        "result under that rule"
    )
    why = []
    if short:
        why.append(
            f"{short} {'turn was' if short == 1 else 'turns were'} rejected or trimmed for margin, "
            "or left no free balance"
        )
    if liquidated:
        why.append("the run was liquidated")
    if not why:
        return normal, None
    return normal, (
        f"This run turned an isolated position in one fill and {' and '.join(why)}: that is where "
        f"Hyperliquid may differ. The worst turn would have {worst}, but with a liquidation the "
        "result can change far more than those figures (up to +948 and -678 USDC on 10,000 in 400 "
        "random runs)"
    )
