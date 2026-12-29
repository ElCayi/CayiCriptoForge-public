"""Lo que enseña el panel de trades de un run, para un agente (`/api/runs/{run}/trades`).

Lo mismo que `web/src/tradesmodel.ts` saca en el navegador de `/grid` (en un run de rejilla) o de
trades.parquet con las métricas del run (en los demás): las vistas y con cuál se abre, las filas
de una con su duración, sus totales, sus avisos y, con un filtro, qué filas deja y la suma de su
Net PnL ("Filtered net PnL"). Los totales salen siempre del servidor, nunca de sumar filas (la
regla del panel, Pie-a): aquí solo se eligen y se rotulan.

Es un segundo cálculo de lo que hace tradesmodel.ts, y no un tercero de nada:
tests/test_panel_parity.py pasa las mismas fuentes por los dos y falla si dicen algo distinto.
"""

from typing import Any, TypeGuard

from cayiforge.backtest.grid_pnl import END_OF_DATA, LIQUIDATION, OPEN, STOP

# Las vistas, con su nombre en la pestaña (VIEW_LABELS).
VIEWS = {"cycles": "Round trips", "lots": "Unpaired lots", "positions": "Position history"}
SIDES = ("all", "long", "short")
# Cómo se cierra un lote, en el orden del filtro del panel (LOT_EXITS de tradesmodel.ts, atada a
# grid_pnl.py por web/test/trades.test.mjs).
LOT_EXITS = (STOP, END_OF_DATA, LIQUIDATION, OPEN)
NOT_AVAILABLE = "not available"
FORFEIT_LABEL = "Forfeit (liquidated rows − forfeit = Liquidation loss)"
UNBALANCED = "These rows do not add up to the run's result"
UNCHECKED = "These rows could not be checked against the run's result"
FILTERED = "Filtered net PnL"

type Columns = dict[str, list[Any]]


def views_of(grid: dict[str, Any] | None) -> list[str]:
    """Enumera las vistas de un run en el orden de sus pestañas: las del grid o Position history."""
    return ["cycles", "lots"] if grid is not None else ["positions"]


def first_view(grid: dict[str, Any] | None) -> str:
    """Elige la vista con que se abre: la primera, salvo en un grid liquidado (los lotes).

    Ahí están la Liquidation loss y el forfeit (Fo-2-a): lo dice `liquidation_loss` en `summary`,
    que solo está si hubo liquidación.
    """
    if grid is not None and "liquidation_loss" in grid["summary"]:
        return "lots"
    return views_of(grid)[0]


def table_of(grid: dict[str, Any] | None, trades: Columns, view: str) -> Columns | None:
    """Busca la tabla de una vista; None si el grid no se deja repartir."""
    if grid is None:
        return trades
    return grid["lots"] if view == "lots" else grid["cycles"]


def with_duration(table: Columns) -> Columns:
    """Añade la columna `duration`: `closed_at` − `opened`, en ms; None si la fila sigue abierta."""
    opened = table.get("opened", [])
    closed = table.get("closed_at", [None] * len(opened))
    duration = [
        c - o if is_number(o) and is_number(c) else None
        for o, c in zip(opened, closed, strict=True)
    ]
    return table | {"duration": duration}


def grid_total(summary: dict[str, Any], metric: str, label: str) -> dict[str, Any]:
    """Escribe una cifra del resumen del grid; sin cifra ("not available"), con el motivo."""
    value = summary.get(metric)
    reason = None if is_number(value) else summary.get("reason")
    return {"label": label, "metric": metric, "value": value, "reason": reason}


def forfeit_line(summary: dict[str, Any]) -> dict[str, Any] | None:
    """Construye la línea del forfeit, sin tono: ninguna sin liquidación ni con forfeit 0 (Fz-0-a).

    Sin cifra, sale siempre, con su motivo.
    """
    if "forfeit" not in summary:
        return None
    forfeit = summary["forfeit"]
    line = {"label": FORFEIT_LABEL, "neutral": True}
    if is_number(forfeit):
        return None if forfeit == 0 else line | {"value": forfeit}
    reason = summary.get("reason")
    if forfeit is None and reason is None:
        reason = "it cannot be computed"
    return line | {"value": NOT_AVAILABLE, "reason": reason}


def totals(grid: dict[str, Any] | None, metrics: dict[str, Any], view: str) -> list[dict]:
    """Construye los totales de una vista, del servidor (`totalsOf`).

    Grid profit en los ciclos; Inventory PnL, Liquidation loss (si hubo) y el forfeit en los
    lotes; Net PnL y Net funding del run en Position history.
    """
    if grid is None:
        return [
            {
                "label": label,
                "metric": key,
                "value": v if is_number(v := metrics.get(key)) else None,
            }
            for key, label in [("net_pnl", "Net PnL"), ("funding", "Net funding")]
        ]
    summary = grid["summary"]
    if view == "cycles":
        return [grid_total(summary, "grid_profit", "Grid profit")]
    lines = [grid_total(summary, "inventory_pnl", "Inventory PnL")]
    if "liquidation_loss" in summary:
        lines.append(grid_total(summary, "liquidation_loss", "Liquidation loss"))
    if forfeit := forfeit_line(summary):
        lines.append(forfeit)
    return lines


def notices(grid: dict[str, Any] | None, open_positions: int | None, view: str) -> list[str]:
    """Escribe los avisos sobre las filas de una vista (`noticesOf`).

    El reparto que no se puede hacer, el que no cuadra (Pie-a) o el que no se pudo comprobar; en
    Position history, las posiciones abiertas al final, que no llevan su no realizado.
    """
    if grid is not None:
        summary = grid["summary"]
        if table_of(grid, {}, view) is None:
            return [f"This run cannot be split: {summary['reason']}"]
        if summary["status"] == "ok":
            return []
        if summary["status"] == "unchecked":
            return [f"{UNCHECKED}: {summary['reason']}"]
        return [UNBALANCED]
    if open_positions is None:
        return ["Open positions unknown: the rows may not add up to Net PnL"]
    if open_positions > 0:
        s = "" if open_positions == 1 else "s"
        return [f"{open_positions} open position{s}: the rows do not add up to Net PnL"]
    return []


def kept(table: Columns, side: str, exit_kind: str) -> list[int]:
    """Elige las filas de `table` que deja el filtro (`keepRow`), en su orden.

    El de Exit kind, solo si la tabla tiene la columna (la de los lotes).
    """
    sides = table.get("side")
    exits = table.get("exit")
    rows = len(next(iter(table.values()), []))
    return [
        i
        for i in range(rows)
        if (side == "all" or (sides is not None and sides[i] == side))
        and (exit_kind == "all" or exits is None or exits[i] == exit_kind)
    ]


def filter_values(table: Columns | None, column: str) -> list[str]:
    """Enumera los valores con que se puede filtrar `table` por `column`, como en el panel.

    En `side`, long y short; en `exit`, los que hay (`exitKinds`): los de LOT_EXITS en su orden
    y, detrás, los demás. Sin la columna (o sin tabla), ninguno: solo "all".
    """
    values = None if table is None else table.get(column)
    if values is None:
        return []
    if column == "side":
        return list(SIDES[1:])
    seen = list(dict.fromkeys(str(v) for v in values))
    return [k for k in LOT_EXITS if k in seen] + [v for v in seen if v not in LOT_EXITS]


def check_filter(name: str, value: str, values: list[str], shown: str) -> None:
    """Comprueba que el filtro `name` sea "all" o uno de `values`, los de la vista `shown`.

    :raises ValueError: si no, con los que hay: un filtro que no casa con nada daría 0 filas y
        una suma de 0 que parecería cierta.
    """
    if value == "all" or value in values:
        return
    valid = ", ".join(["all", *values])
    raise ValueError(f"{name}={value!r} is not in the view {shown}; valid: {valid}")


def filtered_line(grid: dict[str, Any] | None, table: Columns, rows: list[int]) -> dict:
    """Suma el Net PnL de `rows`, en su orden: la línea "Filtered net PnL" (`filteredLine`).

    "not available" si el reparto del grid no es "ok" (Pie-a) o si alguna fila no tiene cifra.
    """
    if grid is not None and grid["summary"]["status"] != "ok":
        return {"label": FILTERED, "value": NOT_AVAILABLE, "reason": grid["summary"]["reason"]}
    net = table.get("net_pnl")
    total = 0.0
    for i in rows:
        v = net[i] if net is not None else None
        if not is_number(v):
            return {"label": FILTERED, "value": NOT_AVAILABLE,
                    "reason": "some visible row has no Net PnL"}  # fmt: skip
        total += v
    return {"label": FILTERED, "value": total, "reason": None}


def is_number(v: object) -> TypeGuard[int | float]:
    """Dice si `v` es un número de JSON (no un texto, None ni un booleano)."""
    return isinstance(v, int | float) and not isinstance(v, bool)


def view(
    grid: dict[str, Any] | None,
    trades: Columns,
    metrics: dict[str, Any],
    open_positions: int | None,
    wanted: str | None = None,
    side: str = "all",
    exit_kind: str = "all",
) -> dict[str, Any]:
    """Construye lo que enseña Trades de un run en la vista `wanted` (None: la de fábrica).

    :param grid: lo que da `/grid` en un run de rejilla; None en los demás, que enseñan `trades`
        (trades.parquet por columnas; vacía si el run no la tiene) con sus `metrics` y
        `open_positions` (los de `/api/runs/{run}`).
    :param side: el filtro de lado: "all", "long" o "short" (en una tabla sin la columna `side`,
        solo "all").
    :param exit_kind: el de cómo se cerró un lote: "all" o uno de los que hay en la columna `exit`
        de la vista (en una tabla sin ella, solo "all"), como el filtro del panel.
    :raises ValueError: con una vista que el run no tiene o un filtro que no casa con ninguna de
        sus filas posibles (lo que ofrece el panel), con los que hay.
    """
    views = views_of(grid)
    shown = wanted or first_view(grid)
    if shown not in views:
        raise ValueError(f"this run has no view {shown}; it has {', '.join(views)}")
    table = table_of(grid, trades, shown)
    check_filter("side", side, filter_values(table, "side"), shown)
    check_filter("exit", exit_kind, filter_values(table, "exit"), shown)
    rows = [] if table is None else kept(table, side, exit_kind)
    filtering = side != "all" or exit_kind != "all"
    return {
        "views": views,
        "view": shown,
        "label": VIEWS[shown],
        "rows": table if table is None or grid is None else with_duration(table),
        "totals": totals(grid, metrics, shown),
        "notices": notices(grid, open_positions, shown),
        "filter": {"side": side, "exit": exit_kind},
        "kept": rows,
        "filtered": filtered_line(grid, table, rows) if table is not None and filtering else None,
    }
