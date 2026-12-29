"""Las marcas del gráfico de un run: dónde lo liquidaron, dónde se paró el grid y su cierre final.

Una lista corta (`events` de `/chart`), cada una en la vela que contiene su instante, con la regla
de `chart.bar_open`, como los fills. Solo con lo que el run guardó, y nunca de orders.parquet: en
los runs liquidados trae una orden a mercado que no ocurrió (el cierre de la estrategia al
pararse, sin fills), a otro precio que la liquidación. (El reparto del grid, del que salen la
Liquidation loss y el forfeit, sí lee orders.parquet, pero solo sus límites, para saber el nivel
de cada una.)

- `liquidation`, de `run.liquidation` de run.json; con la Liquidation loss y el forfeit de un grid
  con el mismo contrato que `summary` de `/grid` (grid_pnl.summary).
- `stop`, de `grid_stop_ts` y `grid_stop_reason` de las métricas: un grid sin posición se para sin
  ningún fill.
- `end`, el cierre a mercado de un grid al acabar los datos, que sin marca parece una señal. Lo
  clasifica `grid_pnl.non_grid_exit`, lo mismo que la columna Exit kind de la tabla de lotes:
  gráfico y tabla nunca se contradicen. En los demás runs, todos sus fills son a mercado y nada
  distingue ese cierre: no se marca.

El stop y `end` van una marca por orden de cierre, con todos sus fills: Nautilus parte una orden a
mercado que no cabe en el libro de la barra, y el cierre es uno solo.
"""

from pathlib import Path

import pandas as pd

from cayiforge.backtest import grid_pnl
from cayiforge.data.bars import Interval
from cayiforge.panel import chart

LIQUIDATION, STOP, END = "liquidation", "stop", "end"


def events(
    path: Path,
    run: dict,
    metrics: dict,
    fills: pd.DataFrame,
    interval: Interval,
    candles: pd.DatetimeIndex,
) -> list[dict]:
    """Construye las marcas del run guardado en `path`, en orden de tiempo.

    Cada una lleva `kind` (`LIQUIDATION`, `STOP` o `END`), `time` (la apertura de su vela, en
    segundos UTC), `ts` (su instante, en ms UTC), `fills` (las posiciones en fills.parquet de sus
    fills; vacía si no tiene), `fill` (el primero; null sin ninguno) y `price` (el medio de sus
    fills, ponderado por cantidad; null sin ellos; en la liquidación, el de `run.liquidation`,
    con fill o sin él). Además, la liquidación, `backstop`, `after_fills`, `liquidation_loss`,
    `forfeit` y `forfeit_reason`, y el stop, `reason` (el código de metric_help.STOP_REASONS),
    `detail` (lo que sigue al código; null sin él) y `first` (si es la parada; false en el cierre
    de una orden suya posterior). Lo que el run no guardó llega null, nunca false. Como los fills,
    solo las de las velas de `candles`.

    :param run: run.json, ya leído.
    :param metrics: metrics.json, ya leído.
    :param fills: fills.parquet tal como está guardado (con `ts_event`, aunque no tenga filas).
    """
    grid = grid_pnl.is_grid(path)
    stop = metrics.get("grid_stop_ts")
    stop_ts = pd.Timestamp(stop) if stop else None
    closes = exit_orders(fills, stop_ts) if grid else []
    found = []
    if liq := run.get("liquidation"):
        found.append(liquidation_mark(path, liq, fills, grid))
    if stop_ts is not None:
        stopped = [rows for kind, rows in closes if kind == grid_pnl.STOP]
        found += stop_marks(stop_ts, metrics.get("grid_stop_reason"), fills, stopped)
    found += [
        mark(END, pd.Timestamp(fills.ts_event.iloc[rows[0]]), fills, rows)
        for kind, rows in closes
        if kind == grid_pnl.END_OF_DATA
    ]
    found.sort(key=lambda e: e["ts"])
    return on_candles(found, interval, candles)


def liquidation_mark(path: Path, liq: dict, fills: pd.DataFrame, grid: bool) -> dict:
    """Construye la marca de la liquidación de run.json (`liq`).

    Su fill es el que runner.fills añade con la orden `LIQUIDATION` (los runs más antiguos no lo
    tienen). El precio es el de la liquidación. En un grid, `liquidation_loss` y `forfeit` son los
    de `summary` de `/grid`, y `forfeit_reason`, su `reason` cuando el forfeit no es un número (por
    qué no se puede dar; la ficha del Run lo enseña, Fo-3-b); en los demás runs, que no tienen
    reparto, null las tres.
    """
    rows = []
    if "order_type" in fills.columns:
        rows = (fills.order_type == grid_pnl.LIQUIDATION_ORDER).to_numpy().nonzero()[0].tolist()
    event = mark(LIQUIDATION, pd.Timestamp(liq["ts"], tz="UTC"), fills, rows[:1])
    loss = forfeit = reason = None
    if grid:
        split, card = grid_pnl.shown(path)
        summary = grid_pnl.summary(split, card, liquidated=True)
        loss, forfeit = summary.get("liquidation_loss"), summary.get("forfeit")
        if not isinstance(forfeit, float | int):
            reason = summary.get("reason")
    return event | {
        "price": liq["price"],
        "backstop": liq.get("backstop"),
        "after_fills": liq.get("after_fills"),
        "liquidation_loss": loss,
        "forfeit": forfeit,
        "forfeit_reason": reason,
    }


def stop_marks(
    stop_ts: pd.Timestamp, reason: str | None, fills: pd.DataFrame, orders: list[list[int]]
) -> list[dict]:
    """Construye las marcas del stop del grid, en `stop_ts`: una por orden de cierre.

    `reason` es `grid_stop_reason`: el código de STOP_REASONS y, tras ": ", su detalle. `orders`
    son los fills de cada orden que la columna Exit kind cierra como stop, en su orden. La primera
    va en `stop_ts`; un grid parado sin posición no tiene ninguna y su marca va sin fill. Si
    hubiera más (hoy no pasa), cada una va en el instante de su primer fill, para que la tabla no
    tenga un stop sin marca. Solo la primera lleva `first`: la web no lo deduce, porque
    `on_candles` quita las marcas de las velas que faltan y la primera que llegara podría ser otra.
    """
    code, _, detail = str(reason or "").partition(": ")
    first, *later = orders or [[]]
    marks = [mark(STOP, stop_ts, fills, first) | {"first": True}]
    marks += [
        mark(STOP, pd.Timestamp(fills.ts_event.iloc[rows[0]]), fills, rows) | {"first": False}
        for rows in later
    ]
    return [m | {"reason": code or None, "detail": detail or None} for m in marks]


def mark(kind: str, ts: pd.Timestamp, fills: pd.DataFrame, rows: list[int]) -> dict:
    """Construye lo común de una marca: su instante y sus fills (`rows`), si tiene.

    `ts` se queda entero (en ns) hasta `on_candles`, que saca de él la vela y luego lo pasa a ms.
    El precio es el medio de los fills, ponderado por su cantidad.
    """
    price = None
    if rows:
        qty, px = fills.quantity.iloc[rows].astype(float), fills.price.iloc[rows].astype(float)
        price = float((qty * px).sum() / qty.sum())
    return {
        "kind": kind,
        "ts": ts,
        "fill": rows[0] if rows else None,
        "fills": rows,
        "price": price,
    }


def exit_orders(fills: pd.DataFrame, stop_ts: pd.Timestamp | None) -> list[tuple[str, list[int]]]:
    """Agrupa por orden los fills de un grid que no son de la rejilla: su Exit kind y sus filas.

    Por `client_order_id` de fills.parquet (nunca de orders.parquet), en el orden de su primer
    fill. El Exit kind de cada orden es el de su primer fill (`exit_kinds`).
    """
    kinds = exit_kinds(fills, stop_ts)
    orders: dict[str, list[int]] = {}
    for row in kinds:
        orders.setdefault(str(fills.client_order_id.iloc[row]), []).append(row)
    return [(kinds[rows[0]], rows) for rows in orders.values()]


def exit_kinds(fills: pd.DataFrame, stop_ts: pd.Timestamp | None) -> dict[int, str]:
    """Clasifica los fills de un grid que no son de la rejilla, por su posición en fills.parquet.

    Con `grid_pnl.non_grid_exit`, la misma regla de la columna Exit kind de los lotes, frente al
    stop del grid (`stop_ts`, None si no se paró). Si alguno no se deja clasificar (una orden de
    otro tipo), ninguno: el reparto tampoco tiene esa columna.
    """
    if "order_type" not in fills.columns:
        return {}
    out = {}
    for row, (kind, ts) in enumerate(zip(fills.order_type, fills.ts_event, strict=True)):
        if kind == "LIMIT":
            continue
        try:
            out[row] = grid_pnl.non_grid_exit(str(kind), pd.Timestamp(ts), stop_ts)
        except grid_pnl.Unreadable:
            return {}
    return out


def on_candles(marks: list[dict], interval: Interval, candles: pd.DatetimeIndex) -> list[dict]:
    """Deja solo las marcas de las velas de `candles`, con la apertura de la suya en `time`.

    La vela sale de `ts` entero (en ns) con `chart.bar_open`, el mismo cálculo que la de los fills:
    truncado antes a ms, un instante justo tras el cierre de una vela caería en la anterior. Luego
    `ts` pasa a ms, y `time` va en segundos UTC, como el de los fills.
    """
    out = []
    for event in marks:
        opens = chart.bar_open(event["ts"], interval)
        if opens in candles:
            out.append(event | {"ts": event["ts"].value // 10**6, "time": opens.value // 10**9})
    return out
