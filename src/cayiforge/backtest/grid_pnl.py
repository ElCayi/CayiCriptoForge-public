"""Grid profit e Inventory PnL de un run de rejilla, calculados al leerlo.

Parte el resultado de un grid en lo que cobraron sus ciclos y lo que hizo el inventario, a partir
de lo que el run ya guarda (fills, órdenes, niveles, equity, funding, métricas y la liquidación de
run.json). No lo usa el backtest: está fuera del hash del simulador, así que cambiarlo no
invalida ninguna prueba, y vale también para los runs antiguos.

Reglas (docs/backtest.md, "Grid profit e Inventory PnL"):
- Emparejado por niveles vecinos (como OKX y Hummingbot): una compra de la rejilla en el nivel L
  cierra un corto abierto en L + 1, y una venta en L, un largo abierto en L − 1; si no lo hay,
  abre un lote en su nivel. Cada ciclo vale paso × cantidad menos las comisiones de sus dos patas.
- Los fills que no son de la rejilla (el cierre del stop, el del fin de datos, la liquidación y las
  órdenes stop y take) nunca forman ciclos: cierran lotes, que van enteros a Inventory PnL, o a la
  pérdida por liquidación los que cerró ella. Lo que quede abierto al final se valora al último
  precio.
- Grid profit e Inventory PnL se calculan cada uno por su lado y se comprueba que, con la pérdida
  por liquidación y el funding, sumen el Net PnL del run. Si no cuadran, salen como "not
  available" con su motivo: nunca se fuerza el cuadre con un resto.
- FILO (último en entrar, primero en salir, como el grid de futuros de Binance) se calcula a la
  vez, como dato: la ficha lo enseña solo si da otra cifra. Con compras y ventas de la rejilla en
  un mismo instante, cuyo orden no guarda el run, se calcula con los dos órdenes uniformes (en
  todos esos instantes, las compras primero o las ventas primero); si no coinciden, es
  "ambiguous" con las dos cifras. Solo esos dos: con dos o más instantes así, una
  mezcla podría dar otra cifra aunque ellos coincidan.
- Un run que no se deja repartir (una límite que no está en ningún nivel, una orden de otro tipo,
  una tabla vacía o sin la columna que hace falta) no da cifras: la ficha dice por qué
  (`shown`), y nunca se cae por ello.
"""

import json
import math
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

# Hasta dónde se da por cuadrado: medio céntimo de USDC.
TOLERANCE = 0.005
NOT_AVAILABLE = "not available"
# Cómo se cerró un lote sin pareja (`exit` de la tabla de lotes). La web los repite en
# `LOT_EXITS` (web/src/tradesmodel.ts), atada a esta línea por web/test/trades.test.mjs.
STOP, END_OF_DATA, LIQUIDATION, OPEN = "stop", "end of data", "liquidation", "open"
# Y con una orden stop o take de la estrategia: no es `STOP`, el cierre de la rejilla al salirse de
# su rango. La web los pone detrás de los que repite.
STOP_LOSS, TAKE_PROFIT = "stop loss", "take profit"
# Lo que añade a la ficha del run (metric_help.METRICS). `liquidation_loss`, solo si hubo
# liquidación.
METRICS = ("grid_profit", "inventory_pnl", "liquidation_loss", "grid_breakdown_check", "grid_filo")

# Los fills que no son de la rejilla y sabe repartir: los cierres a mercado (stop y fin de datos),
# la liquidación (runner.fills) y los stops y takes, que solo reducen.
MARKET, LIQUIDATION_ORDER = "MARKET", "LIQUIDATION"
TRIGGERED = {"STOP_LIMIT": STOP_LOSS, "LIMIT_IF_TOUCHED": TAKE_PROFIT}

# Las tablas de un run de rejilla, las que lee el reparto (`is_grid`).
GRID_TABLES = ("levels", "orders", "fills", "equity", "funding")
# Las columnas de fills.parquet que lee el reparto.
FILL_COLUMNS = [
    "ts_event", "client_order_id", "order_side", "order_type", "quantity", "price", "commission",
    "slippage",
]  # fmt: skip
CYCLE_COLUMNS = [
    "opened", "closed_at", "side", "entry_level", "exit_level", "quantity", "entry_px", "exit_px",
    "commissions", "slippage", "gross_pnl", "net_pnl", "entry_fill", "exit_fill",
]  # fmt: skip
LOT_COLUMNS = [
    "opened", "closed_at", "side", "level", "quantity", "entry_px", "exit_px", "exit",
    "commissions", "slippage", "gross_pnl", "net_pnl", "entry_fill", "exit_fill",
]  # fmt: skip
# Las columnas de ciclos y lotes que apuntan a sus fills: su posición en fills.parquet, tal como
# está guardado (de 0 en adelante; sin `seq`, así que vale también en los runs antiguos). Un lote
# abierto no tiene `exit_fill`.
FILL_REFERENCES = ["entry_fill", "exit_fill"]


class Unreadable(Exception):
    """El run no se puede repartir; el mensaje, en inglés, es el motivo que enseña la ficha."""


@dataclass
class Lot:
    """Una cantidad abierta por un fill y aún sin cerrar.

    `side` es +1 si es larga y −1 si es corta; `level`, el nivel de la rejilla (None si la abrió
    un fill que no es de ella); `entry_fill`, la posición en fills.parquet del fill que la abrió.
    Comisión y deslizamiento, por unidad de cantidad: al cerrar una parte, se lleva su parte.
    """

    entry_fill: int
    opened: pd.Timestamp
    side: int
    level: int | None
    qty: float
    px: float
    commission: float
    slippage: float


@dataclass
class Fill:
    """Un fill del run: `side` +1 compra, −1 venta; `level`, None si no es de la rejilla.

    `row` es su posición en fills.parquet, tal como está guardado.
    """

    row: int
    ts: pd.Timestamp
    side: int
    qty: float
    px: float
    commission: float  # por unidad
    slippage: float  # por unidad
    level: int | None
    order_type: str


@dataclass
class Pairing:
    """Lo que da un emparejado: ciclos y lotes cerrados sin pareja, con lo que quedó abierto."""

    cycles: list[dict] = field(default_factory=list)
    lots: list[dict] = field(default_factory=list)
    open: list[Lot] = field(default_factory=list)


@dataclass
class Breakdown:
    """El reparto de un run de rejilla.

    `liquidation_loss` es None sin liquidación. `check` es "ok" si las líneas suman el Net PnL
    del run; si no, su motivo, y entonces Grid profit, Inventory PnL y la pérdida por liquidación
    no valen ("not available" en la ficha). `forfeit` es lo que la liquidación se quedó además
    de cerrar la posición a su precio (positivo si es pérdida; negativo si devuelve lo que habría
    dejado la cuenta en negativo); va dentro de `liquidation_loss`. Es None sin liquidación y
    también cuando no se puede calcular (la cross que se queda la cuenta entera): entonces
    `liquidation_loss` es NaN, no la cifra sin él, y `check` dice "unchecked".
    """

    cycles: pd.DataFrame
    lots: pd.DataFrame
    grid_profit: float
    inventory_pnl: float
    liquidation_loss: float | None
    forfeit: float | None
    funding: float
    net_pnl: float
    check: str
    filo_profit: float
    filo_cycles: int
    # FILO con el otro orden posible dentro de los instantes con compras y ventas (las ventas
    # primero), si da otro Grid profit u otros ciclos; None si coincide o no hay tales instantes.
    filo_other: tuple[float, int] | None = None

    @property
    def reconciled(self) -> bool:
        """Dice si las líneas suman el Net PnL del run."""
        return self.check == "ok"

    def metrics(self) -> dict[str, object]:
        """Devuelve lo que se enseña en la ficha (METRICS), con "not available" si no cuadra."""

        def shown(value: float) -> float | str:
            return value if self.reconciled else NOT_AVAILABLE

        out: dict[str, object] = {
            "grid_profit": shown(self.grid_profit),
            "inventory_pnl": shown(self.inventory_pnl),
        }
        if self.liquidation_loss is not None:
            out["liquidation_loss"] = shown(self.liquidation_loss)
        out["grid_breakdown_check"] = self.check
        filo = self.filo_text()
        if filo is not None:
            out["grid_filo"] = filo
        return out

    def filo_text(self) -> str | None:
        """Dice qué daría el grid de futuros de Binance (FILO), o None si da lo mismo que Emp-a.

        "ambiguous", con las dos cifras, si depende del orden de compras y ventas de un mismo
        instante. Solo se prueban los dos órdenes uniformes (`in_order`): que coincidan no
        descarta que una mezcla dé otra cifra.
        """
        if self.filo_other is not None:
            other, _ = self.filo_other
            return (
                f"ambiguous: Binance futures grid (FILO) would give {self.filo_profit:+,.2f} USDC "
                f"with the buys first or {other:+,.2f} USDC with the sells first"
            )
        if same_result((self.grid_profit, len(self.cycles)), (self.filo_profit, self.filo_cycles)):
            return None
        cycles = "cycle" if self.filo_cycles == 1 else "cycles"
        return (
            f"Binance futures grid (FILO) would give {self.filo_profit:+,.2f} USDC in "
            f"{self.filo_cycles} {cycles}"
        )


def same_result(a: tuple[float, int], b: tuple[float, int]) -> bool:
    """Dice si dos emparejados dan el mismo Grid profit (al medio céntimo) y los mismos ciclos."""
    return a[1] == b[1] and math.isclose(a[0], b[0], abs_tol=TOLERANCE)


def shown(run_dir: Path) -> tuple[Breakdown | None, dict[str, object]]:
    """Reparte un run guardado para enseñarlo, sin que un fallo tumbe la ficha.

    :returns: el reparto y lo que añade a la ficha (`Breakdown.metrics`). Si el run no es de
        rejilla, (None, {}); si no se puede repartir, (None, sus cifras como "not available" y
        `grid_breakdown_check` con el motivo).
    """
    try:
        split = read(run_dir)
    except Unreadable as exc:
        return None, unavailable(str(exc))
    # Lo que no se previó también va a la ficha con su motivo, no a un 500 que la tumbe.
    except Exception as exc:
        return None, unavailable(f"the run's tables cannot be read ({type(exc).__name__}: {exc})")
    return split, split.metrics() if split else {}


def summary(
    split: Breakdown | None, card: dict[str, object], *, liquidated: bool
) -> dict[str, object]:
    """Devuelve lo que necesitan los totales de la tabla de trades (`/grid`).

    Lo de la ficha (`card`, de `shown`) más el estado del reparto por separado: `status`, el
    código de `grid_breakdown_check` ("ok", "does not add up" o "unchecked"), y `reason`, su
    motivo (None si cuadra). Si hubo liquidación (`liquidated`, de run.json), también `forfeit`,
    que no tiene fila en ninguna tabla: None si no se puede calcular, "not available" si el
    reparto no cuadra por otra causa. Un run liquidado que no se deja repartir (`split` None)
    lleva `liquidation_loss` y `forfeit` como "not available", para no confundirse con uno sin
    liquidación, que no trae ninguna de las dos claves.
    """
    check = str(card["grid_breakdown_check"])
    status, _, reason = check.partition(": ")
    out = card | {"status": status, "reason": reason or None}
    if split is None:
        if liquidated:
            out |= {"liquidation_loss": NOT_AVAILABLE, "forfeit": NOT_AVAILABLE}
        return out
    if split.liquidation_loss is None:
        return out
    if split.forfeit is None:
        out["forfeit"] = None
    elif split.reconciled:
        out["forfeit"] = split.forfeit
    else:
        out["forfeit"] = NOT_AVAILABLE
    return out


def unavailable(reason: str) -> dict[str, object]:
    """Devuelve lo que enseña la ficha de un run de rejilla que no se puede repartir."""
    return {
        "grid_profit": NOT_AVAILABLE,
        "inventory_pnl": NOT_AVAILABLE,
        "grid_breakdown_check": f"unchecked: {reason}",
        "grid_filo": NOT_AVAILABLE,
    }


def read(run_dir: Path) -> Breakdown | None:
    """Calcula el reparto de un run guardado; None si no es de rejilla (no tiene sus tablas).

    :raises Unreadable: si el run no se deja repartir; otras, si una tabla no se puede leer.
    """
    if not is_grid(run_dir):
        return None
    fills = pd.read_parquet(run_dir / "fills.parquet")
    if "client_order_id" not in fills.columns:
        # Un run sin fills se guarda sin sus columnas (runner.fills). Un grid que no operó también
        # tiene su reparto: 0, 0 y, si el run tampoco ganó ni perdió, "ok".
        fills = pd.DataFrame(columns=FILL_COLUMNS)
    run = json.loads((run_dir / "run.json").read_text())
    config = json.loads((run_dir / "config.json").read_text())
    return breakdown(
        fills=fills,
        orders=pd.read_parquet(run_dir / "orders.parquet"),
        levels=pd.read_parquet(run_dir / "levels.parquet"),
        equity=pd.read_parquet(run_dir / "equity.parquet"),
        funding=pd.read_parquet(run_dir / "funding.parquet"),
        metrics=json.loads((run_dir / "metrics.json").read_text()),
        liquidation=run.get("liquidation"),
        # Las configs antiguas sin margin_mode se ejecutaban en cross (config.py).
        isolated=config.get("account", {}).get("margin_mode") == "isolated",
    )


def is_grid(run_dir: Path) -> bool:
    """Dice si un run guardado es de rejilla: si tiene las tablas que reparte (`GRID_TABLES`)."""
    return all((run_dir / f"{name}.parquet").is_file() for name in GRID_TABLES)


def breakdown(
    fills: pd.DataFrame,
    orders: pd.DataFrame,
    levels: pd.DataFrame,
    equity: pd.DataFrame,
    funding: pd.DataFrame,
    metrics: dict,
    liquidation: dict | None,
    isolated: bool,
) -> Breakdown:
    """Reparte el resultado de un run de rejilla con las tablas que guarda (ver el módulo).

    :param metrics: las de metrics.json; usa `net_pnl` y `grid_stop_ts`.
    :param liquidation: la de run.json, o None.
    :param isolated: si el run usaba margen isolated (decide lo que se queda una liquidación).
    :raises Unreadable: si el run no se deja repartir (ver el módulo).
    """
    if equity.empty:
        raise Unreadable("the equity curve is empty")
    if "net_pnl" not in metrics:
        raise Unreadable("metrics.json has no net_pnl")
    buys_first, sells_first = in_order(parse_fills(fills, orders, levels))
    stop = metrics.get("grid_stop_ts")
    stop_ts = pd.Timestamp(stop) if stop else None
    # A Emp-a no le importa el orden de compras y ventas de un instante: dentro de una barra solo
    # se llenan órdenes que ya esperaban, y dos niveles vecinos nunca las tienen a la vez.
    paired = pair_by_neighbours(buys_first, stop_ts)
    filo = filo_result(pair_filo(buys_first, stop_ts))
    other = filo_result(pair_filo(sells_first, stop_ts)) if sells_first is not None else None

    last_price = float(equity.price.iloc[-1])
    still_open = [lot_row(lot, lot.qty, None, last_price, OPEN) for lot in paired.open]
    cycles = typed(pd.DataFrame(paired.cycles, columns=CYCLE_COLUMNS))
    lots = typed(pd.DataFrame(paired.lots + still_open, columns=LOT_COLUMNS))

    liquidated = lots.exit == LIQUIDATION
    forfeit, unchecked = liquidation_forfeit(liquidation, equity, isolated)
    liquidation_loss = None
    # Sin saltar los NaN: uno tiene que llegar al cuadre, no desaparecer de la suma.
    if liquidation is not None:
        # Sin el forfeit no se sabe: un 0 en su lugar daría una cifra que parece comprobada.
        kept = math.nan if forfeit is None else forfeit
        liquidation_loss = float(lots.net_pnl[liquidated].sum(skipna=False)) - kept
    grid_profit = float(cycles.net_pnl.sum(skipna=False))
    inventory_pnl = float(lots.net_pnl[~liquidated].sum(skipna=False))
    funding_paid = float(funding.payment.sum(skipna=False)) if len(funding) else 0.0
    net_pnl = float(metrics["net_pnl"])
    gap = grid_profit + inventory_pnl + (liquidation_loss or 0.0) + funding_paid - net_pnl
    return Breakdown(
        cycles=cycles,
        lots=lots,
        grid_profit=grid_profit,
        inventory_pnl=inventory_pnl,
        liquidation_loss=liquidation_loss,
        forfeit=forfeit,
        funding=funding_paid,
        net_pnl=net_pnl,
        check=check_text(gap, unchecked),
        filo_profit=filo[0],
        filo_cycles=filo[1],
        filo_other=other if other is not None and not same_result(filo, other) else None,
    )


def filo_result(pairing: Pairing) -> tuple[float, int]:
    """Resume un emparejado FILO: su Grid profit y su número de ciclos."""
    return float(sum(c["net_pnl"] for c in pairing.cycles)), len(pairing.cycles)


def check_text(gap: float, unchecked: str | None) -> str:
    """Escribe el resultado del cuadre (`grid_breakdown_check`; códigos en metric_help).

    :param gap: lo que las líneas suman de más (o de menos) frente al Net PnL del run, en USDC.
    :param unchecked: por qué no se puede comprobar, o None si se puede.
    """
    if unchecked:
        return f"unchecked: {unchecked}"
    if not math.isfinite(gap):
        return "unchecked: some figure of the run is not a number"
    if abs(gap) > TOLERANCE:
        return f"does not add up: the lines are {gap:+,.2f} USDC off the net PnL"
    return "ok"


def typed(table: pd.DataFrame) -> pd.DataFrame:
    """Da sus tipos a una tabla de ciclos o de lotes, también vacía.

    `opened` y `closed_at`, fechas UTC (sin cierre, NaT); `entry_fill` y `exit_fill`, enteros
    con nulo (un lote abierto no tiene `exit_fill`).
    """
    for name in ("opened", "closed_at"):
        table[name] = pd.to_datetime(table[name], utc=True)
    return table.astype(dict.fromkeys(FILL_REFERENCES, "Int64"))


def parse_fills(fills: pd.DataFrame, orders: pd.DataFrame, levels: pd.DataFrame) -> list[Fill]:
    """Pasa los fills a `Fill`, con el nivel de la rejilla de cada límite (por su precio límite).

    En el orden de fills.parquet; los ordena `in_order`.

    :raises Unreadable: si una límite no está en ningún nivel, o hay un fill de otro tipo.
    """
    level_of_price = {
        round(float(p), 9): int(lv) for lv, p in zip(levels.level, levels.price, strict=True)
    }
    limit_price = {
        str(cid): float(px)
        for cid, kind, px in zip(orders.client_order_id, orders.type, orders.price, strict=True)
        if kind == "LIMIT"
    }
    out = []
    off_level = 0
    for row, record in enumerate(fills.to_dict("records")):
        price = limit_price.get(str(record["client_order_id"]))
        level = level_of_price.get(round(price, 9)) if price is not None else None
        kind = str(record["order_type"])
        if kind == "LIMIT" and level is None:
            off_level += 1
        elif kind not in ("LIMIT", MARKET, LIQUIDATION_ORDER, *TRIGGERED):
            raise Unreadable(f"a fill of a {kind} order is neither from the grid nor a close")
        qty = float(record["quantity"])
        out.append(
            Fill(
                row=row,
                ts=pd.Timestamp(record["ts_event"]),
                side=1 if record["order_side"] == "BUY" else -1,
                qty=qty,
                px=float(record["price"]),
                commission=float(record["commission"]) / qty,
                slippage=float(record["slippage"]) / qty,
                level=level,
                order_type=kind,
            )
        )
    if off_level:
        fills_are = "fill is" if off_level == 1 else "fills are"
        raise Unreadable(f"{off_level} grid limit {fills_are} not on a level")
    return out


def in_order(fills: list[Fill]) -> tuple[list[Fill], list[Fill] | None]:
    """Ordena los fills de las dos formas posibles: con las compras primero y con las ventas.

    Por instante y, en el mismo, primero los de la rejilla: las límites se llenan dentro de la
    barra, y el cierre a mercado del stop o del fin de datos, a su cierre (una liquidación tras
    fills de la misma barra va después de ellos, runner.fills). Dentro de un instante, el orden en
    que se llenaron no se sabe. En cada lado se rehace con el camino del precio: las compras de la
    más alta a la más baja (el precio bajó por ellas) y las ventas de la más baja a la más alta.
    Entre lados no hay camino que valga: la vela pudo subir y bajar en cualquier orden. La
    columna `seq` de los runs nuevos no sirve aquí: en Nautilus 1.231 sale de una clave de orden
    por precio que se desborda a precios de BTC (Mejora Continua, run 21, 3.3), así que guarda un
    artefacto del motor, no el orden del mercado.

    Son los dos órdenes uniformes, el mismo lado primero en todos los instantes: con
    dos o más instantes con compras y ventas, una mezcla podría dar otra cifra aunque estos dos
    coincidan, y no se prueba.

    Un instante con un stop o un take va como está guardado. Ahí sí se sabe el orden: el del camino
    que el simulador eligió para la barra, que llena él entera (venue.fill_whole_bar), y qué lotes
    cerró el stop depende de lo que se llenó antes que él.

    :returns: los dos órdenes; el segundo, None si ningún instante tiene compras y ventas.
    """
    known = {f.ts for f in fills if f.order_type in TRIGGERED}
    buys_first = sorted(fills, key=lambda f: order_key(f, 1, known))
    sells_first = sorted(fills, key=lambda f: order_key(f, -1, known))
    return buys_first, (sells_first if sells_first != buys_first else None)


def order_key(f: Fill, first: int, known: Collection[pd.Timestamp] = ()) -> tuple:
    """Da la clave con que `in_order` ordena un fill, con el lado `first` (+1 o −1) primero.

    :param known: los instantes cuyos fills van como están guardados.
    """
    if f.ts in known:
        return (f.ts, False, 0, f.row)
    if f.level is None:  # los que no son de la rejilla, en el orden del run (sorted es estable)
        return (f.ts, True, 0, 0.0)
    return (f.ts, False, 0 if f.side == first else 1, -f.px if f.side > 0 else f.px)


def pair_by_neighbours(fills: list[Fill], stop_ts: pd.Timestamp | None) -> Pairing:
    """Empareja cada fill de la rejilla con el lote contrario del nivel vecino (Emp-a).

    Dentro de un nivel, el lote más antiguo primero. Los fills que no son de la rejilla cierran
    lotes contrarios, el más reciente primero (como cierra Nautilus la posición neta, da igual
    cuáles: la suma no cambia).
    """
    result = Pairing()
    for f in fills:
        if f.level is None:
            exit_kind = non_grid_exit(f.order_type, f.ts, stop_ts)
            rest = close_lots(result, f, newest_opposite(result, f), exit_kind)
        else:
            neighbour = f.level + 1 if f.side > 0 else f.level - 1
            matches = [lot for lot in result.open if lot.side == -f.side and lot.level == neighbour]
            rest = close_lots(result, f, matches, None)
        if rest > 0:
            result.open.append(open_lot(f, rest))
    return result


def pair_filo(fills: list[Fill], stop_ts: pd.Timestamp | None) -> Pairing:
    """Empareja como Binance: cada fill que reduce la posición cierra el último lote abierto.

    En un run sin huecos de precio da lo mismo que `pair_by_neighbours`. Los fills que no son de
    la rejilla tampoco forman ciclos aquí.
    """
    result = Pairing()
    for f in fills:
        exit_kind = non_grid_exit(f.order_type, f.ts, stop_ts) if f.level is None else None
        rest = close_lots(result, f, newest_opposite(result, f), exit_kind)
        if rest > 0:
            result.open.append(open_lot(f, rest))
    return result


def newest_opposite(result: Pairing, f: Fill) -> list[Lot]:
    """Devuelve los lotes abiertos del lado contrario a `f`, del más reciente al más antiguo."""
    return [lot for lot in reversed(result.open) if lot.side == -f.side]


def non_grid_exit(order_type: str, ts: pd.Timestamp, stop_ts: pd.Timestamp | None) -> str:
    """Dice cómo cierra lotes un fill que no es de la rejilla.

    Liquidación, el stop de la rejilla, fin de datos, o una orden stop o take. Por el tipo de su
    orden y su instante (`ts`), frente al del stop del grid (`stop_ts`, None si no se paró). Es la
    clasificación de la columna `exit` de los lotes, y la de las marcas del gráfico
    (panel/events.py): los dos dicen siempre lo mismo.

    :raises Unreadable: si no es de ninguna de esas.
    """
    if order_type == LIQUIDATION_ORDER:
        return LIQUIDATION
    if order_type in TRIGGERED:
        return TRIGGERED[order_type]
    if order_type != MARKET:
        raise Unreadable(f"a fill of a {order_type} order is neither from the grid nor a close")
    return STOP if stop_ts is not None and ts >= stop_ts else END_OF_DATA


def close_lots(result: Pairing, f: Fill, candidates: list[Lot], exit_kind: str | None) -> float:
    """Cierra con `f` los lotes `candidates`, en su orden; devuelve la cantidad que sobra.

    Los candidatos son todos del lado contrario a `f`. Con `exit_kind` None, cada cierre es un
    ciclo; si no, un lote cerrado sin pareja.
    """
    rest = f.qty
    for lot in candidates:
        if rest <= 0:
            break
        qty = min(lot.qty, rest)
        if exit_kind is None:
            result.cycles.append(cycle_row(lot, qty, f))
        else:
            result.lots.append(lot_row(lot, qty, f, f.px, exit_kind))
        lot.qty = round(lot.qty - qty, 9)
        rest = round(rest - qty, 9)
    result.open = [lot for lot in result.open if lot.qty > 0]
    return rest


def open_lot(f: Fill, qty: float) -> Lot:
    """Abre un lote de `qty` con el fill `f`."""
    return Lot(f.row, f.ts, f.side, f.level, qty, f.px, f.commission, f.slippage)


def cycle_row(lot: Lot, qty: float, f: Fill) -> dict:
    """Construye la fila de un ciclo: `qty` del lote `lot` cerrada por el fill `f`."""
    row = closed_part(lot, qty, f, f.px)
    return row | dict(entry_level=lot.level, exit_level=f.level)


def lot_row(lot: Lot, qty: float, f: Fill | None, px: float, exit_kind: str) -> dict:
    """Construye la fila de un lote sin pareja: `qty` de `lot` cerrada a `px` (o valorada en él).

    :param f: el fill que lo cierra; None si sigue abierto.
    """
    row = closed_part(lot, qty, f, px)
    return row | dict(level=lot.level, exit=exit_kind)


def closed_part(lot: Lot, qty: float, f: Fill | None, px: float) -> dict:
    """Construye lo común a un ciclo y a un lote sin pareja: `qty` de `lot` cerrada a `px`.

    Por el fill `f`, o None si sigue abierto (sin cierre ni `exit_fill`). Las comisiones y el
    deslizamiento son los de la entrada más los del cierre, en la proporción de `qty`.
    """
    commission, slippage = (f.commission, f.slippage) if f else (0.0, 0.0)
    commissions = qty * (lot.commission + commission)
    slipped = qty * (lot.slippage + slippage)
    gross = lot.side * qty * (px - lot.px)
    return dict(
        opened=lot.opened,
        closed_at=f.ts if f else None,
        side="long" if lot.side > 0 else "short",
        quantity=qty,
        entry_px=lot.px,
        exit_px=px,
        commissions=commissions,
        slippage=slipped,
        gross_pnl=gross,
        net_pnl=gross - commissions - slipped,
        entry_fill=lot.entry_fill,
        exit_fill=f.row if f else None,
    )


def liquidation_forfeit(
    liquidation: dict | None, equity: pd.DataFrame, isolated: bool
) -> tuple[float | None, str | None]:
    """Calcula lo que la liquidación se quedó además de cerrar la posición a su precio.

    Con la regla de backtest/venue.py (`liquidate`): la liquidación a mercado deja al trader lo
    que respaldaba la posición menos su pérdida, comisión y deslizamiento (nada más se pierde),
    salvo que eso sea negativo, y entonces no deja nada; la backstop se queda con todo el
    respaldo. El respaldo, en isolated, es el margen aislado (la fila de la liquidación lo
    guarda); en cross, el balance de la cuenta, que el run no guarda: si la liquidación la dejó a
    cero, no se puede comprobar.

    :returns: lo que se quedó (positivo si es pérdida; None sin liquidación o si no se puede
        calcular) y, si no se puede calcular, el motivo.
    """
    if liquidation is None:
        return None, None
    q, price = liquidation["position"], liquidation["price"]
    if isolated and "isolated_margin" not in equity.columns:
        raise Unreadable("the equity curve has no isolated_margin for the isolated liquidation")
    if isolated:
        at_price = float(equity.isolated_margin.iloc[-1]) + q * (price - liquidation["avg_px"])
        if liquidation["backstop"]:
            return at_price, None
        left = at_price - liquidation["fee"] - liquidation["slippage"]
        return min(left, 0.0), None
    if not liquidation["backstop"] and liquidation["equity"] > 0:
        return 0.0, None
    return None, (
        "the cross liquidation took the whole account, whose balance before it the run does not "
        "keep"
    )
