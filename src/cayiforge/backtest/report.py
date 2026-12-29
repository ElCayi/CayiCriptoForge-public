"""Informe HTML de una ejecución: un solo archivo, sin conexión, junto a sus resultados.

    python -m cayiforge.backtest report <run_id>      # escribe runs/<run_id>/report.html

Cifras clave arriba, y debajo un gráfico por pregunta, cada uno con un solo eje: equity,
drawdown, precio con los fills (y los niveles, si es un grid), exposición, margen aislado y costes
acumulados. Al final, las tablas. Visor mínimo: el dashboard completo se diseñará aparte.
"""

import html
import json
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
from plotly.offline import get_plotlyjs

from cayiforge.backtest.metric_help import METRICS, WARNINGS, format_metric

# Paleta categórica de referencia (validada: tres primeros huecos, modo claro) y tinta de texto.
BLUE, ORANGE, AQUA = "#2a78d6", "#eb6834", "#1baf7a"
CRITICAL = "#d03b3b"
INK, INK_2, MUTED, GRID, SURFACE = "#0b0b0b", "#52514e", "#8a8984", "#e6e5e1", "#fcfcfb"
MAX_POINTS = 20_000  # por serie: más puntos no se ven y hacen pesado el archivo
# Las columnas de fills.parquet que leen los gráficos. Un run sin fills la guarda sin ninguna
# (runner.fills), y sin ellas no se dibujarían vacíos.
FILL_COLUMNS = [
    "ts_event",
    "order_side",
    "order_type",
    "quantity",
    "price",
    "commission",
    "slippage",
]


def write(run_dir: Path) -> Path:
    """Escribe report.html en `run_dir` a partir de sus archivos y devuelve su ruta."""
    run = json.loads((run_dir / "run.json").read_text())
    cfg = json.loads((run_dir / "config.json").read_text())
    metrics = json.loads((run_dir / "metrics.json").read_text())
    tables = {p.stem: pd.read_parquet(p) for p in sorted(run_dir.glob("*.parquet"))}
    eq, fills = tables["equity"], tables["fills"]
    if fills.empty:
        fills = pd.DataFrame(columns=FILL_COLUMNS)
    charts = [
        line_chart(eq, "equity", "Equity (USDC)", "USDC"),
        drawdown_chart(eq, metrics["capital"]),
        price_chart(eq, fills, tables.get("levels"), run["liquidation"]),
        line_chart(eq, "exposure", "Exposure (notional / equity, signed)", "x"),
    ]
    worst = "liq_distance_worst" in eq  # los runs antiguos solo la traen al cierre
    liq = "liq_distance_worst" if worst else "liq_distance"
    if liq in eq and eq[liq].notna().any():
        title = f"Liquidation distance, {'worst price' if worst else 'at close'} (% of price)"
        charts.append(line_chart(eq, liq, title, "%", scale=100))
    if (eq.get("isolated_margin", pd.Series([0.0])) > 0).any():
        charts.append(line_chart(eq, "isolated_margin", "Isolated margin (USDC)", "USDC"))
    charts.append(costs_chart(fills, tables["funding"]))
    body = "\n".join(
        [
            f"<h1>{html.escape(run['run_id'])}</h1>",
            f"<p class=sub>{html.escape(cfg['strategy']['path'])} · {cfg['data']['instrument']} · "
            f"{cfg['data']['start']} → {cfg['data']['end']} · commit "
            f"{(run['git']['commit'] or '?')[:8]}{' (dirty)' if run['git']['dirty'] else ''}"
            "</p>",
            *[warning(w) for w in run.get("warnings", [])],
            tiles(metrics),
            *[fig.to_html(full_html=False, include_plotlyjs=False) for fig in charts],
            "<h2>Metrics</h2>",
            table(pd.DataFrame({"value": metrics}).rename_axis("metric").reset_index()),
            "<h2>Config</h2>",
            f"<pre>{html.escape(json.dumps(cfg, indent=2))}</pre>",
            "<h2>Trades</h2>",
            table(tables["trades"]),
        ]
    )
    out = run_dir / "report.html"
    out.write_text(PAGE.format(title=html.escape(run["run_id"]), js=get_plotlyjs(), body=body))
    return out


def tiles(m: dict) -> str:
    """Construye la fila de cifras clave, con el nombre y el formato del panel (metric_help).

    La liquidación va aparte, en rojo, con su instante.
    """
    keys = ["total_return", "max_drawdown", "sharpe", "cagr", "commissions", "slippage_paid"]
    keys.append("funding")
    # Los runs antiguos solo traen la distancia al cierre; se enseña con su nombre, no como la otra.
    old = "liquidation_distance_min" in m and "liquidation_distance_worst" not in m
    keys.append("liquidation_distance_min" if old else "liquidation_distance_worst")
    keys.append("grid_round_trips" if "grid_round_trips" in m else "trades")
    cells = [tile(METRICS[k].label, format_metric(m.get(k), k)) for k in keys]
    if m["liquidated"]:
        when = format_metric(m["liquidation_ts"], "liquidation_ts")
        cells.append(tile(f"✖ {METRICS['liquidated'].label}", when, " critical"))
    return f"<div class=tiles>{''.join(cells)}</div>"


def tile(label: str, value: str, extra_class: str = "") -> str:
    """Una cifra clave: su nombre encima y el valor debajo."""
    label, value = html.escape(label), html.escape(value)
    return f"<div class='tile{extra_class}'><span>{label}</span><b>{value}</b></div>"


def warning(w: dict | str) -> str:
    """Pinta un aviso del run; al pasar el ratón, su explicación (los runs antiguos no la traen)."""
    if isinstance(w, str):  # runs anteriores a los códigos: solo el texto
        return f"<p class=warn>⚠ {html.escape(w)}</p>"
    note = WARNINGS.get(w["code"])
    title = f" title='{html.escape(note.help)}'" if note else ""
    return f"<p class=warn{title}>⚠ {html.escape(w['text'])}</p>"


def thin(df: pd.DataFrame, column: str) -> pd.DataFrame:
    """Reduce la columna `column` de `df`, con su `ts`, a unos MAX_POINTS puntos (MinMax).

    De cada tramo de filas seguidas se quedan su mínimo y su máximo, con sus tiempos y en orden:
    no se pierde ni un pico ni un valle, aunque caigan en el mismo tramo. Un tramo sin ningún
    valor deja un NaN, para que la línea se corte ahí en vez de unir sus dos lados.
    """
    df = df[["ts", column]].reset_index(drop=True)
    if len(df) <= MAX_POINTS:
        return df
    size = -(-len(df) // (MAX_POINTS // 2))  # filas por tramo; dos puntos de cada uno
    values = df[column].dropna()
    by = values.groupby(values.index // size)
    lows, highs = by.idxmin(), by.idxmax()  # índice: el tramo; valor: la fila
    starts = df.index[::size]
    gaps = starts[~(starts // size).isin(lows.index)]
    keep = pd.Index(lows).union(pd.Index(highs)).union(gaps)
    return df.loc[keep].reset_index(drop=True)


def base(fig: go.Figure, title: str, unit: str) -> go.Figure:
    """Aplica el estilo común: títulos y ejes en tinta de texto, rejilla discreta, hover en x."""
    fig.update_layout(
        title={"text": title, "font": {"color": INK, "size": 15}, "x": 0},
        paper_bgcolor=SURFACE,
        plot_bgcolor=SURFACE,
        font={"color": INK_2, "family": "system-ui, sans-serif", "size": 12},
        height=320,
        margin={"l": 60, "r": 20, "t": 40, "b": 30},
        hovermode="x unified",
        legend={"orientation": "h", "y": 1.12, "x": 1, "xanchor": "right"},
    )
    fig.update_xaxes(gridcolor=GRID, linecolor=GRID)
    fig.update_yaxes(gridcolor=GRID, linecolor=GRID, title_text=unit, zerolinecolor=MUTED)
    return fig


def drawdown_chart(eq: pd.DataFrame, capital: float) -> go.Figure:
    """Dibuja la caída desde el máximo previo de equity, en %."""
    peak = eq.equity.cummax().clip(lower=capital)
    dd = pd.DataFrame({"ts": eq.ts, "dd": (eq.equity / peak - 1) * 100})
    d = thin(dd, "dd")
    fig = go.Figure(
        go.Scattergl(
            x=d.ts, y=d.dd, name="drawdown", fill="tozeroy", line={"color": BLUE, "width": 1}
        )
    )
    return base(fig, "Drawdown (%)", "%").update_layout(showlegend=False)


def price_chart(
    eq: pd.DataFrame, fills: pd.DataFrame, levels: pd.DataFrame | None, liquidation: dict | None
) -> go.Figure:
    """Dibuja el precio con compras (▲) y ventas (▼), los niveles del grid y la liquidación."""
    e = thin(eq, "price")
    fig = go.Figure(
        go.Scattergl(x=e.ts, y=e.price, name="price", line={"color": MUTED, "width": 1})
    )
    if "liq_price" in eq and eq.liq_price.notna().any():
        liq = thin(eq, "liq_price")  # cada serie con sus propios extremos e instantes
        fig.add_trace(
            go.Scattergl(
                x=liq.ts, y=liq.liq_price, name="liquidation price",
                line={"color": CRITICAL, "width": 1, "dash": "dash"},
            )
        )  # fmt: skip
    if levels is not None:
        for p in levels.price:
            fig.add_hline(y=p, line={"color": GRID, "width": 1, "dash": "dot"})
    for side, color, symbol, name in (
        ("BUY", AQUA, "triangle-up", "buys"),
        ("SELL", ORANGE, "triangle-down", "sells"),
    ):
        f = fills[fills.order_side == side]
        fig.add_trace(
            go.Scattergl(
                x=f.ts_event,
                y=f.price,
                mode="markers",
                name=name,
                marker={"color": color, "symbol": symbol, "size": 9,
                        "line": {"color": SURFACE, "width": 1}},
                customdata=f[["quantity", "order_type"]],
                hovertemplate="%{y:,.2f} · %{customdata[0]} · %{customdata[1]}",
            )
        )  # fmt: skip
    if liquidation:
        fig.add_trace(
            go.Scatter(
                x=[pd.Timestamp(liquidation["ts"], tz="UTC")],
                y=[liquidation["price"]],
                mode="markers+text",
                name="liquidation",
                text=["✖ liquidation"],
                textposition="top center",
                marker={"color": CRITICAL, "symbol": "x", "size": 12},
            )
        )
    return base(fig, "Price and fills", "price")


def line_chart(
    eq: pd.DataFrame, column: str, title: str, unit: str, scale: float = 1.0
) -> go.Figure:
    """Dibuja una columna de la curva de equity como línea (adelgazada con `thin`)."""
    e = thin(eq, column)
    e[column] = e[column] * scale
    fig = go.Figure(
        go.Scattergl(x=e.ts, y=e[column], name=column, line={"color": BLUE, "width": 2})
    )
    return base(fig, title, unit).update_layout(showlegend=False)


def costs_chart(fills: pd.DataFrame, funding: pd.DataFrame) -> go.Figure:
    """Dibuja los costes acumulados en USDC: comisiones, slippage y funding pagado (neto)."""
    fig = go.Figure()
    series = [
        ("fees", fills.ts_event, fills.commission.cumsum(), BLUE),
        ("slippage", fills.ts_event, fills.slippage.cumsum(), ORANGE),
        ("funding paid", funding.ts, (-funding.payment).cumsum(), AQUA),
    ]
    for name, x, y, color in series:
        if len(y):
            fig.add_trace(
                go.Scattergl(x=x, y=y, name=name, line={"color": color, "width": 2, "shape": "hv"})
            )
    return base(fig, "Cumulative costs (USDC; negative funding = received)", "USDC")


def table(df: pd.DataFrame, limit: int = 500) -> str:
    """Pinta una tabla HTML (las primeras `limit` filas, si hay más)."""
    note = f"<p class=sub>First {limit} of {len(df)} rows.</p>" if len(df) > limit else ""
    return note + df.head(limit).to_html(index=False, classes="data", float_format="{:,.4f}".format)


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{title}</title>
<script>{js}</script>
<style>
body {{ background: #fcfcfb; color: #0b0b0b; font: 14px system-ui, sans-serif;
       max-width: 1200px; margin: 24px auto; padding: 0 16px; }}
h1 {{ font-size: 20px; margin-bottom: 4px; }} h2 {{ font-size: 16px; margin-top: 32px; }}
.sub {{ color: #52514e; margin-top: 0; }}
.warn {{ color: #0b0b0b; background: #fdf3dc; border-left: 4px solid #fab219; padding: 6px 10px; }}
.tiles {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 16px 0; }}
.tile {{ border: 1px solid #e6e5e1; border-radius: 6px; padding: 8px 12px; min-width: 120px; }}
.tile span {{ display: block; color: #52514e; font-size: 12px; }}
.tile b {{ font-size: 18px; }}
.tile.critical {{ border-color: #d03b3b; }} .tile.critical span {{ color: #d03b3b; }}
table.data {{ border-collapse: collapse; font-size: 12px; }}
table.data td, table.data th {{ border-bottom: 1px solid #e6e5e1; padding: 3px 8px;
                                 text-align: right; }}
pre {{ background: #f0efec; padding: 8px; font-size: 12px; overflow-x: auto; }}
</style></head><body>
{body}
</body></html>
"""
