"""API del panel sobre el almacén de runs (docs/backtest.md) y el catálogo, y sus estantes.

    GET /api/help                         qué es cada métrica, con su formato, cada aviso del
                                          run, cada valor con código y cada fila de procedencia
                                          (backtest/metric_help.py), y las entradas de
                                          src/cayiforge/panel/glossary.md
    GET /api/warnings                     avisos sobre los datos, no ligados a un run, con su
                                          ayuda: si las velas de Hyperliquid del catálogo son
                                          viejas (STALE_AFTER), si no hay o si no se pueden
                                          leer (freshness.py)
    GET /api/data                         qué hay en el catálogo, para la página Data: cada
                                          instrumento con el rango de cada marco y el de su
                                          funding, y el cierre de la última vela de 1m de
                                          Hyperliquid (catalogview.py). Solo nombres de
                                          archivo y sin el lock: una serie que falla o está a
                                          medias de una escritura, en `problems` de su
                                          instrumento; un fallo de todo, en `error`; nunca un
                                          500
    GET /api/server                       el estado del servidor según el badge de
                                          Healthchecks.io (health.py): `status` (up, down o
                                          unknown), `text` y `help`; null sin badge configurado
    GET /api/trials                       el juicio del registro de pruebas: cada familia con su
                                          listón, sus pruebas y todo lo que impide congelarlas, y
                                          las congeladas (trialsview.py). No crea el registro
    GET /api/runs                         una fila por run (la del índice), el más reciente primero
    GET /api/runs/{run_id}                run.json, config.json, metrics.json, las columnas
                                          de cada tabla y si los cambios sin commitear tocaban
                                          el simulador, con sus avisos (provenance.py), y
                                          `open_positions`: cuántas filas de trades.parquet
                                          siguen abiertas al final (null si no guarda
                                          `closed`). No llevan su no realizado, así que con
                                          ellas la tabla no suma el Net PnL del run.
                                          En un run de rejilla, las métricas traen también
                                          las del reparto del grid (backtest/grid_pnl.py);
                                          si no se puede repartir, sin cifras y con el motivo
                                          en `grid_breakdown_check`, nunca un error. En
                                          todos, también la referencia de hold
                                          (backtest/hold_ref.py), igual: si no se puede
                                          calcular, el motivo en `hold_check`.
                                          `quote_currency`, la moneda de cotización del
                                          instrumento, la de su definición en el catálogo
                                          (chart.quote_currency: USDT, USDC, USD; "quote" si
                                          no la tiene): en ella van sus precios (también en
                                          /chart, /tpo y /volume-profile, que la traen).
    GET /api/runs/{run_id}/tables/{name}  una tabla del run entera (equity, fills, levels...)
    GET /api/runs/{run_id}/grid           el reparto de un run de rejilla: sus ciclos (`cycles`,
                                          cuyo total es el Grid profit), sus lotes sin pareja
                                          (`lots`, el Inventory PnL y la pérdida por
                                          liquidación) y sus cifras (`summary`, las de la
                                          ficha con el estado del reparto, `status` y
                                          `reason`, y el `forfeit` de la liquidación:
                                          grid_pnl.summary); null si el run no es de
                                          rejilla. Si no se puede repartir, `cycles` y `lots`
                                          son null y `summary` dice por qué
    GET /api/runs/{run_id}/chart?tf=1h    velas, curva de equity y fills alineados (chart.py),
                                          de 1m a 1d y en 1w (de lunes a lunes, desde las de 1d);
                                          `series=equity,liq_distance` limita las columnas;
                                          `avg_px` es null donde no hay posición
                                          (chart.without_flat_avg_px);
                                          cada fill lleva `time`, la apertura de su vela
                                          (chart.bar_open), y `fill`, su posición en
                                          fills.parquet (la de `entry_fill` y `exit_fill`
                                          en /grid);
                                          `events`, las marcas de la liquidación, del stop
                                          del grid y de su cierre al acabar los datos
                                          (events.py), con su vela en `time` como los fills;
                                          `hold_equity` es la curva de la referencia de hold
                                          (nula si no se puede calcular), que solo se da si se
                                          pide.
                                          Con más de MAX_CANDLES velas, 413: hay que pedir un
                                          marco mayor. `warnings` dice si el catálogo no cubre
                                          el run entero en ese marco; `gaps`, las velas que
                                          le faltan entre dos que sí tiene. En 1w, `days` de
                                          `candles` dice de cuántos días de 1d se hizo cada
                                          semana (7, o menos si al catálogo le faltan).
                                          `warmup`, los cierres y los volúmenes de hasta
                                          chart.WARMUP velas antes del run, solo para calentar
                                          los indicadores (los del precio y los del volumen).
                                          `reconstructed`, los minutos de 1m del run que no se
                                          grabaron sino que se rehicieron con trades de otra
                                          fuente (data/reconstruct.py), en tramos seguidos de la
                                          apertura del primero a la del último; en todos los
                                          marcos, siempre de minutos. Tal como constaban en el
                                          registro cuando se lanzó el run (`created_at`).
                                          `reconstructed_candles`, las velas de este marco que
                                          el panel marca por ello (su apertura;
                                          chart.reconstructed_candles).
                                          `studies=` (studies.py): los indicadores del panel en
                                          cada vela, calculados con cayiforge.indicators y
                                          calentados con `warmup`, por el nombre con que los
                                          copia el panel ("EMA 20", "BB 20 2.0 upper", "%B 20
                                          2.0", "Volume EMA 5"): `default` (los de fábrica) o
                                          una lista como `ema:20,bb:20:2,percent_b:20:2,
                                          volume_ema:5`; sin él, `studies` va vacío. Como
                                          mucho studies.MAX_LINES líneas (400) y
                                          MAX_STUDY_VALUES líneas × velas (413: hay que pedir
                                          un marco mayor o menos indicadores)
    GET /api/runs/{run_id}/trades         lo que enseña Trades (tradesview.py): las vistas
                                          (`views`) y la que se da (`view=`; sin él, la que
                                          abre el panel), sus filas (`rows`: /grid o la tabla
                                          trades, con `duration` en ms en las de un grid; null
                                          si no se deja repartir), sus totales y sus avisos;
                                          con `side=` (long, short) o `exit=` (cómo cerró un
                                          lote), las filas que deja (`kept`) y la suma de su
                                          Net PnL (`filtered`)
    GET /api/runs/{run_id}/tpo?period=day el TPO del run (tpo.py), siempre de velas de 30m: sus
                                          perfiles por día, semana (`week`) o mes (`month`),
                                          en UTC, con las marcas de cada tramo, el POC y la
                                          Value Area, y los POC prolongados hasta que una vela
                                          los pisa, también los de antes del run que seguían
                                          desnudos al abrirse su primer periodo. `row` fija la
                                          fila, en la moneda de cotización del instrumento
                                          (`quote_currency`, la de su definición en el
                                          catálogo: USDT, USDC, USD); sin ella, cada perfil
                                          lleva la suya, de su apertura. `joins` (segundos
                                          UTC, separados por comas, cada uno un borde de
                                          periodo): los cierres
                                          tras los que un perfil sigue con el siguiente que
                                          tenga velas; el juntado lleva las suyas en `joined`.
                                          Cada perfil lleva su IB (`ib`, solo por días), sus
                                          single prints (`singles`) y sus colas (`tails`), de
                                          `tail_rows` filas o más (5; de 1 a 50).
                                          `warnings` dice si el catálogo no tiene 30m en todo
                                          el run.
    GET /api/runs/{run_id}/volume-profile?period=day
                                          el perfil de volumen ≈ del run (volprofile.py),
                                          estimado desde velas de 1m, con los periodos del TPO:
                                          el volumen de cada fila, en BTC, el POC y la Value
                                          Area. Su fila tiene un mínimo de 5 por diez mil del
                                          precio; `row` la fija (en `quote_currency`, como en
                                          el TPO), y si es menor, sube al
                                          mínimo (`raised`). Con `pocs=true`, los POC
                                          prolongados, como los del TPO. `joins`, como en el
                                          TPO.
    GET /api/shelves/{kind}               los elementos de un estante (shelves.py): nombre,
                                          `updated_at` y bytes, por nombre
    GET /api/shelves/{kind}/{name}        un elemento, tal como se guardó, con su huella en
                                          `ETag`
    PUT /api/shelves/{kind}/{name}        lo guarda (lo crea o lo pisa; con `If-None-Match: *`,
                                          solo lo crea, y si ya existe da 412 `exists`; con
                                          `If-Match: <ETag>`, solo si nadie lo cambió desde que
                                          se leyó, y si no, 412 `changed-elsewhere`: el motivo,
                                          en `X-Cayiforge-Reason`)
    DELETE /api/shelves/{kind}/{name}     lo borra (con `If-Match`, como PUT)
    GET /api/drawings/{space}             los dibujos de un espacio de trabajo (drawings.py;
                                          `space` es su `id`, o `scratch` sin ninguno cargado),
                                          por instrumento: cada uno con su modelo entero
                                          (herramienta, puntos en ms UTC y precio, texto,
                                          estilo, `author`, `created_at`, `run`, `locked`,
                                          `hidden`), su `fingerprint` y si el panel sabe
                                          pintarlo (`supported`); las uniones de los perfiles
                                          (`joins`, por periodo); `count` y la huella del
                                          espacio entero
    GET /api/drawings/{space}/{instrument}
                                          lo mismo, de un instrumento (BTCUSDT-PERP.BINANCE)
    POST /api/drawings/{space}/{instrument}
                                          cambia dibujos por trazo (Mz-a): `{"cause",
                                          "changes": [{"id", "base", "drawing"}], "joins"?:
                                          {"base", "value"}}`, cada uno con la huella con que se
                                          vio (`base`, null si es nuevo) y cómo queda (null,
                                          borrado). Todos o ninguno: si otro cambió alguno, 412
                                          `changed-elsewhere` con cómo está cada uno
                                          (`conflicts`). El autor y las fechas los pone el panel
    DELETE /api/drawings/{space}          borra los dibujos de un espacio (con `If-Match`: la
                                          huella del espacio entero; sin ella, 428)
    GET /api/drawings/{space}/journal     el diario del espacio: cada cambio, con su autor,
                                          instante, causa (edit, undo, redo, copy, import) y
                                          huellas de antes y de después
    GET /api/position?instrument=&side=&entry=&stop=&target=&leverage=&account=&risk=&entry_type=
                                          los números de la caja largo/corto (position.py),
                                          los mismos de su ficha: cantidad al lote, posición,
                                          margen, liquidación y su %, al objetivo y al stop
                                          (neto, bruto y costes), R:R neto y bruto, funding por
                                          día (media de 7 días del grabado, con su ventana) y la
                                          fila de reglas de Hyperliquid de hoy; si el stop queda
                                          más allá de la liquidación, `stop_beyond_liquidation`,
                                          `liquidation_loss` y `max_safe_leverage`. 422 si no se
                                          puede (stop del lado malo, riesgo 0…)

Las tablas van por columnas ({"columna": [valores]}), los instantes en milisegundos UTC, las
velas en segundos UTC (su apertura) y los NaN como null. Si se le da la interfaz compilada, la
sirve en /. Solo responde a peticiones dirigidas a 127.0.0.1 o localhost: una página de otro
sitio que reenlace su dominio a esta máquina (DNS rebinding) recibe un 400. Toda respuesta lleva
la Content-Security-Policy del panel (CONTENT_SECURITY_POLICY) y nosniff. Solo escribe en sus
estantes (los espacios de trabajo y los dibujos, con su diario), con las defensas de shelves.py y
la regla contra CSRF de docs/panel.md: nunca en lo que juzga (registro, runs, congeladas,
catálogo). Nunca ejecuta nada.
"""

import json
import math
import os
import re
from pathlib import Path
from typing import Any, override

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from cayiforge.backtest import grid_pnl, hold_ref, metric_help, store
from cayiforge.data.bars import gaps
from cayiforge.panel import (
    catalogview,
    chart,
    drawings,
    events,
    freshness,
    glossary,
    position,
    provenance,
    shelves,
    studies,
    tpo,
    tradesview,
    trialsview,
    volprofile,
)
from cayiforge.panel.health import ServerHealth

TABLE_NAME = re.compile(r"[a-z_]+")
# Velas por petición. Más no caben en memoria sin pagarlo: 718 000 velas de 5m (SMA 2020-2026)
# eran 148 MB de JSON y 1,5 GB en el servidor. 100 000 son unos 8 MB: 70 días de 1m o 11 años de 1h.
MAX_CANDLES = 100_000
# Valores de indicadores por petición (`studies=`: líneas × velas). Medido (ronda 8, c30), cada
# valor cuesta unos 67 bytes de pico en el proceso (studies.lines, clean y json.dumps) y unos 83 en
# el servidor: un millón, ~80 MB. Deja pasar siempre las 8 líneas de fábrica del panel con
# MAX_CANDLES velas; 16 líneas, hasta 62.500 velas.
MAX_STUDY_VALUES = 1_000_000
GLOSSARY = store.REPO / "src/cayiforge/panel/glossary.md"
# La fila del TPO fijada a mano, en la moneda de cotización (la de los ajustes del panel): con menos
# de 1, un perfil de un mes de BTC tendría decenas de miles de filas.
MIN_ROW = 1
MAX_ROW = 10_000
# Cuántos single prints seguidos puede pedir el panel para una cola ("Tail rows (min)").
MIN_TAIL_ROWS = 1
MAX_TAIL_ROWS = 50
# Lo más tarde que puede caer una unión, en segundos UTC: el último instante de pandas en ns (año
# 2262). Más allá serían milisegundos (un `Date.now()`), y pandas los tomaría por segundos del año
# ~56.000, que ni se pueden escribir en un mensaje.
MAX_JOIN_SECONDS = pd.Timestamp.max.value // 10**9
# La Content-Security-Policy de todas las respuestas (Csp-1, docs/panel.md): el navegador solo deja
# a la página cargar y pedir cosas de este mismo servidor. Si se colara código en lo que el panel
# enseña (una nota, un espacio de trabajo importado), no podría cargar scripts de fuera ni mandar
# datos a otro sitio, salvo navegando a él (un enlace: la CSP no gobierna las navegaciones), y
# otra página no puede meter el panel en un marco. Parte de 'none' y abre solo lo que el panel usa
# (worker-src no cae en default-src sino en script-src, así que se cierra aparte: no hay workers):
# - img-src data: los iconos de style.css, SVG en data: URL.
# - style-src con un hash: el único <style> en línea, el del logo de TradingView que Lightweight
#   Charts (5.2.1) pone en cada gráfico (`attributionLogo`). Si la librería cambia ese texto, el
#   navegador lo bloquea y el smoke falla: hay que poner el hash nuevo, no 'unsafe-inline'.
# Los `element.style` del código no cuentan como estilos en línea; un `style=` en el HTML, sí.
# connect-src 'self' basta para el badge de Healthchecks.io: lo pide el servidor (health.py).
CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self' 'sha256-3pRED1tOXas1FXFoPb9TGCjmYe9XQsmO9OV23khV2nY='",
        "img-src 'self' data:",
        "connect-src 'self'",
        "worker-src 'none'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    ]
)
SECURITY_HEADERS = [
    (b"content-security-policy", CONTENT_SECURITY_POLICY.encode()),
    # Que el navegador no tome por script o estilo lo que el servidor no sirvió como tal.
    (b"x-content-type-options", b"nosniff"),
    # Csp-3 (docs/panel.md): otra web no puede incrustar respuestas del panel (con <img> o
    # <script>), y al salir de él (el logo de TradingView, un enlace de la ayuda) no se manda su
    # dirección con el puerto.
    (b"cross-origin-resource-policy", b"same-origin"),
    (b"referrer-policy", b"no-referrer"),
]


def create_app(
    root: Path,
    static_dir: Path | None = None,
    shelves_root: Path | None = None,
    registry: Path | None = None,
    health: ServerHealth | None = None,
) -> FastAPI:
    """Construye la aplicación sobre `root`/runs y el catálogo de cada run.

    :param root: directorio con `runs/`, y contra el que se resuelven las rutas relativas del
        catálogo de cada config (como hace el backtest con el directorio actual).
    :param static_dir: la interfaz compilada (web/dist); si no existe, / explica cómo crearla.
    :param shelves_root: dónde van las carpetas de los estantes; por defecto, `root`. Las pruebas
        le dan una temporal, para no tocar nunca los espacios de trabajo reales.
    :param registry: el registro de pruebas que enseña; por defecto, el común (trials.location).
    :param health: el badge del estado del servidor (`ServerHealth.from_env()` al arrancar); sin
        él, /api/server da null y no se pide nada.
    """
    runs_dir = root / "runs"
    # Sin /docs, /redoc ni /openapi.json: nada los usa, y Swagger y ReDoc cargan JS de fuera, que
    # la CSP bloquea (saldrían en blanco).
    app = Panel(title="CayiCriptoForge", docs_url=None, redoc_url=None, openapi_url=None)
    # Sin compresión: en local no ahorra nada y gzip tarda más que construir la respuesta.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    def run_dir(run_id: str) -> Path:
        path = runs_dir / run_id
        if not is_run(path):
            raise HTTPException(404, f"run {run_id} not found")
        return path

    @app.get("/api/help")
    def get_help() -> Response:
        return reply(
            {
                "metrics": metric_help.as_json(),
                **metric_help.notes_as_json(),
                "glossary": glossary.read(GLOSSARY),
            }
        )

    @app.get("/api/warnings")
    def get_warnings() -> Response:
        catalog = root / "data" / "catalog"  # el de la ingesta y el de la config por defecto
        return reply(freshness.warnings(catalog, pd.Timestamp.now(tz="UTC")))

    @app.get("/api/data")
    def get_data() -> Response:
        catalog = root / "data" / "catalog"  # el mismo que mira /api/warnings
        return reply(catalogview.view(catalog, pd.Timestamp.now(tz="UTC")))

    # Síncrona, como las demás: FastAPI la corre en un hilo, y la petición al badge no para el
    # servidor.
    @app.get("/api/server")
    def get_server() -> Response:
        return reply(health.status() if health else None)

    @app.get("/api/trials")
    def get_trials() -> Response:
        return reply(clean(trialsview.view(root, registry)))

    @app.get("/api/runs")
    def list_runs() -> Response:
        dirs = runs_dir.iterdir() if runs_dir.is_dir() else []
        found = [d for d in dirs if is_run(d)]
        return reply(clean([store.index_row(d) for d in sorted(found, reverse=True)]))

    def quote_of(data: dict[str, Any]) -> str:
        """Busca la moneda de cotización del instrumento de la config `data` de un run.

        La de su definición en su catálogo (chart.quote_currency); sin instrumento, sin catálogo
        o sin definición, chart.NO_QUOTE.
        """
        catalog = root / data["catalog"] if isinstance(data.get("catalog"), str) else None
        instrument = data.get("instrument")
        if catalog is None or not catalog.is_dir() or not isinstance(instrument, str):
            return chart.NO_QUOTE
        return chart.quote_currency(ParquetDataCatalog(str(catalog)), instrument)

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> Response:
        path = run_dir(run_id)
        run = read_json(path / "run.json")
        _, split = grid_pnl.shown(path)
        _, hold = hold_ref.shown(path, root)
        config = read_json(path / "config.json")
        return reply(
            {
                "run": run,
                "config": config,
                "quote_currency": quote_of(config.get("data") or {}),
                "metrics": read_json(path / "metrics.json") | clean(split) | clean(hold),
                "tables": {p.stem: pq.read_schema(p).names for p in sorted(path.glob("*.parquet"))},
                "open_positions": open_positions(path),
                "provenance": provenance.classify(run, path),
            }
        )

    @app.get("/api/runs/{run_id}/tables/{name}")
    def get_table(run_id: str, name: str) -> Response:
        path = run_dir(run_id) / f"{name}.parquet"
        if not TABLE_NAME.fullmatch(name) or not path.is_file():
            raise HTTPException(404, f"run {run_id} has no table {name}")
        return reply(columns(pd.read_parquet(path)))

    @app.get("/api/runs/{run_id}/grid")
    def get_grid(run_id: str) -> Response:
        return reply(grid_view(run_dir(run_id)))

    @app.get("/api/runs/{run_id}/trades")
    def get_trades(
        run_id: str,
        view: str | None = None,
        side: str = "all",
        exit_kind: str = Query("all", alias="exit"),
    ) -> Response:
        path = run_dir(run_id)
        grid = grid_view(path)
        trades = path / "trades.parquet"
        table = columns(pd.read_parquet(trades)) if grid is None and trades.is_file() else {}
        metrics = read_json(path / "metrics.json")
        try:
            shown = tradesview.view(
                grid, table, metrics, open_positions(path), view, side, exit_kind
            )
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        return reply(clean(shown))

    @app.get("/api/runs/{run_id}/chart")
    def get_chart(
        run_id: str,
        tf: str = "1m",
        series: str = "",
        wanted_studies: str = Query("", alias="studies"),
    ) -> Response:
        path = run_dir(run_id)
        if tf not in chart.TIMEFRAMES:
            valid = ", ".join(chart.TIMEFRAMES)
            raise HTTPException(400, f"unknown timeframe {tf}; valid: {valid}")
        try:
            asked = studies.parse(wanted_studies)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        interval = chart.TIMEFRAMES[tf]
        data = read_json(path / "config.json")["data"]
        # Con `position` aunque no se pida: la regla de avg_px la lee.
        equity = chart.without_flat_avg_px(pd.read_parquet(path / "equity.parquet"))
        if equity.empty:
            raise HTTPException(404, f"run {run_id} has no equity curve")
        wanted = series.split(",") if series else [c for c in equity.columns if c != "ts"]
        if hold_ref.COLUMN in wanted:
            equity = with_hold(equity, path, root)
        unknown = [c for c in wanted if c == "ts" or c not in equity.columns]
        if unknown:
            raise HTTPException(400, f"the curve has no {', '.join(unknown)}")

        opens = chart.candle_opens(equity.ts.iloc[0], equity.ts.iloc[-1], interval)
        if len(opens) > MAX_CANDLES:
            raise HTTPException(
                413,
                f"the run is {len(opens)} {tf} candles and the limit is {MAX_CANDLES} per "
                "request: pick a larger timeframe",
            )
        values = studies.line_count(asked) * len(opens)
        if values > MAX_STUDY_VALUES:
            raise HTTPException(
                413,
                f"{studies.line_count(asked)} indicator lines × {len(opens)} {tf} candles are "
                f"{values} values and the limit is {MAX_STUDY_VALUES} per request: pick a larger "
                "timeframe or fewer indicators",
            )
        catalog_dir = root / data["catalog"]
        catalog = ParquetDataCatalog(str(catalog_dir))
        bars = chart.candles(catalog, data["instrument"], interval, opens)
        if bars.empty:
            raise HTTPException(
                404, f"the catalog has no {tf} candles of {data['instrument']} in this run"
            )
        warm = chart.warmup(catalog, data["instrument"], interval, opens[0])
        run = read_json(path / "run.json")
        rebuilt = chart.reconstructed_minutes(
            catalog_dir,
            data["instrument"],
            equity.ts.iloc[0],
            equity.ts.iloc[-1],
            pd.Timestamp(run["created_at"]),
        )
        minutes = {
            "start": [first // 1000 for first, _ in rebuilt],
            "end": [last // 1000 for _, last in rebuilt],
        }
        curve = chart.series_at_candles(equity[["ts", *wanted]], bars.index, interval)
        fills = pd.read_parquet(path / "fills.parquet")
        # Un run sin fills la guarda sin sus columnas, ni ts_event (runner.fills). Una tabla sin
        # filas pero con ellas se sirve tal cual, con sus columnas vacías.
        if "ts_event" not in fills.columns:
            fills = pd.DataFrame({"ts_event": pd.DatetimeIndex([], tz="UTC")})
        fill_bars = chart.bar_open(pd.DatetimeIndex(fills.ts_event), interval)
        shown = fill_bars.isin(bars.index)
        metrics = read_json(path / "metrics.json")
        marks = events.events(path, run, metrics, fills, interval, pd.DatetimeIndex(bars.index))
        levels = path / "levels.parquet"
        # En cripto el mercado no cierra: una vela que falta es un fallo de los datos, y el
        # gráfico, que solo pone las que hay, lo escondería.
        holes = gaps(pd.DatetimeIndex(bars.index), interval)
        return reply(
            {
                "tf": tf,
                "instrument": data["instrument"],
                "quote_currency": quote_of(data),
                "candles": {"time": seconds(bars.index), **columns(bars)},
                "series": columns(curve),
                "fills": {
                    "time": seconds(fill_bars[shown]),
                    "fill": shown.nonzero()[0].tolist(),
                    **columns(fills[shown]),
                },
                "events": clean(marks),
                "levels": pd.read_parquet(levels).price.tolist() if levels.is_file() else [],
                "gaps": {
                    "time": seconds(pd.DatetimeIndex(holes.index)),
                    "missing": [hole // interval.delta - 1 for hole in holes],
                },
                "warnings": coverage_warnings(opens, bars.index, tf, len(fills) - shown.sum()),
                "warmup": {
                    "time": seconds(pd.DatetimeIndex(warm.index)),
                    "close": warm.close.tolist(),
                    "volume": warm.volume.tolist(),
                },
                "reconstructed": minutes,
                "reconstructed_candles": chart.reconstructed_candles(
                    tf,
                    seconds(pd.DatetimeIndex(bars.index)),
                    minutes,
                    data.get("execution_bar") or data["bar"],
                ),
                "studies": clean(
                    studies.lines(
                        asked,
                        bars.close.tolist(),
                        bars.volume.tolist(),
                        warm.close.tolist(),
                        warm.volume.tolist(),
                    )
                ),
            }
        )

    def profile_run(
        run_id: str, period: str, row: float | None
    ) -> tuple[ParquetDataCatalog, str, str, pd.Timestamp, pd.Timestamp]:
        """Busca el catálogo, el instrumento, su moneda de cotización y la curva de un run.

        De la curva, su primer y su último instante. Lo que piden el TPO y el perfil de volumen,
        tras comprobar su periodo y su fila (en esa moneda).

        :raises HTTPException: 400 con un periodo o una fila que no valen; 404 sin run o sin curva.
        """
        path = run_dir(run_id)
        if period not in tpo.PERIODS:
            raise HTTPException(400, f"unknown period {period}; valid: {', '.join(tpo.PERIODS)}")
        data = read_json(path / "config.json")["data"]
        catalog = ParquetDataCatalog(str(root / data["catalog"]))
        quote = quote_of(data)
        if row is not None:
            check_range("row", row, MIN_ROW, MAX_ROW, f" {quote}")
        equity = pd.read_parquet(path / "equity.parquet", columns=["ts"])
        if equity.empty:
            raise HTTPException(404, f"run {run_id} has no equity curve")
        return catalog, data["instrument"], quote, equity.ts.iloc[0], equity.ts.iloc[-1]

    @app.get("/api/runs/{run_id}/tpo")
    def get_tpo(
        run_id: str,
        period: str = "day",
        row: float | None = None,
        joins: str = "",
        tail_rows: int = tpo.TAIL_ROWS,
    ) -> Response:
        catalog, instrument, quote, first, last = profile_run(run_id, period, row)
        joined = parse_joins(joins, period)
        check_range("tail_rows", tail_rows, MIN_TAIL_ROWS, MAX_TAIL_ROWS)
        profiles = tpo.for_run(catalog, instrument, period, row, first, last, joined, tail_rows)
        return reply({**profiles, "quote_currency": quote})

    @app.get("/api/runs/{run_id}/volume-profile")
    def get_volume_profile(
        run_id: str,
        period: str = "day",
        row: float | None = None,
        pocs: bool = False,
        joins: str = "",
    ) -> Response:
        catalog, instrument, quote, first, last = profile_run(run_id, period, row)
        joined = parse_joins(joins, period)
        profiles = volprofile.for_run(catalog, instrument, period, row, first, last, pocs, joined)
        return reply({**profiles, "quote_currency": quote})

    shelf_root = shelves_root or root

    @app.get("/api/shelves/{kind}")
    def list_shelf(kind: str) -> Response:
        return reply(shelves.listing(shelf_root, shelves.shelf_for(kind)))

    @app.get("/api/shelves/{kind}/{name}")
    def get_shelf_item(kind: str, name: str) -> Response:
        data = shelves.read(shelf_root, shelves.shelf_for(kind), name)
        return Response(data, media_type="application/json", headers={"ETag": shelves.etag(data)})

    @app.put("/api/shelves/{kind}/{name}", dependencies=[Depends(shelves.same_origin)])
    async def put_shelf_item(kind: str, name: str, request: Request) -> Response:
        shelf = shelves.shelf_for(kind)
        data = await shelves.body(request, shelf.max_bytes)
        create_only = request.headers.get("if-none-match") == "*"
        if_match = request.headers.get("if-match")
        # En un hilo: el cerrojo y el fsync no deben parar el bucle de eventos.
        row, tag = await run_in_threadpool(
            shelves.write, shelf_root, shelf, name, data, create_only, if_match
        )
        response = reply(row)
        response.headers["ETag"] = tag
        return response

    @app.delete("/api/shelves/{kind}/{name}", dependencies=[Depends(shelves.same_origin)])
    def delete_shelf_item(kind: str, name: str, request: Request) -> Response:
        if_match = request.headers.get("if-match")
        shelves.remove(shelf_root, shelves.shelf_for(kind), name, if_match)
        return Response(status_code=204)

    @app.get("/api/position")
    def get_position(
        instrument: str,
        side: str,
        entry: float,
        stop: float,
        target: float,
        leverage: int = position.LEVERAGE,
        account: float = position.ACCOUNT,
        risk: float = position.RISK_PERCENT,
        entry_type: str = "market",
    ) -> Response:
        asked = position.Asked(
            instrument, side, entry, stop, target, leverage, account, risk, entry_type
        )
        catalog = root / "data" / "catalog"
        return reply(position.box(asked, catalog, pd.Timestamp.now(tz="UTC")))

    sketches = drawings.Store(shelf_root)

    @app.get("/api/drawings/{space}")
    def get_space_drawings(space: str) -> Response:
        return reply(sketches.view(space))

    @app.get("/api/drawings/{space}/journal")
    def get_drawings_journal(space: str) -> Response:
        return reply({"space": space, "entries": sketches.history(space)})

    @app.get("/api/drawings/{space}/{instrument}")
    def get_drawings(space: str, instrument: str) -> Response:
        return reply(sketches.view(space, instrument))

    @app.post("/api/drawings/{space}/{instrument}", dependencies=[Depends(shelves.same_origin)])
    async def change_drawings(space: str, instrument: str, request: Request) -> Response:
        data = await shelves.body(request, drawings.MAX_REQUEST_BYTES)
        # El autor, por la vía de entrada (Cv-1): lo que llega de la página del panel es de Cayi.
        status, out = await run_in_threadpool(
            sketches.change, space, instrument, shelves.loads(data), "cayi"
        )
        if status == 412:
            return JSONResponse(out, 412, headers={shelves.REASON: "changed-elsewhere"})
        return reply(out)

    @app.delete("/api/drawings/{space}", dependencies=[Depends(shelves.same_origin)])
    def delete_drawings(space: str, request: Request) -> Response:
        sketches.delete(space, request.headers.get("if-match"), "cayi")
        return Response(status_code=204)

    if static_dir and static_dir.is_dir():
        app.mount("/", Interface(directory=static_dir, html=True))
    else:

        @app.get("/")
        def no_interface() -> Response:
            return Response("The interface is not built: ./scripts/panel.sh builds it.\n")

    return app


class Panel(FastAPI):
    """La aplicación del panel: FastAPI con SECURITY_HEADERS en todas las respuestas.

    `add_middleware` dejaría fuera el 500 de una excepción: Starlette pone `ServerErrorMiddleware`
    por fuera de los middlewares de usuario. Aquí SecurityHeaders envuelve la pila entera, así que
    las llevan también ese 500 y el 400 de TrustedHostMiddleware, para uvicorn y para TestClient.
    """

    @override
    def build_middleware_stack(self) -> ASGIApp:
        """La pila de Starlette, envuelta en SecurityHeaders."""
        return SecurityHeaders(super().build_middleware_stack())


class SecurityHeaders:
    """Pone SECURITY_HEADERS en todas las respuestas, de la interfaz y de la API.

    Un middleware ASGI a secas, sin `BaseHTTPMiddleware`, que haría pasar cada respuesta (los JSON
    del gráfico, de varios MB) por una cola más.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Envuelve `app`."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Responde como `app`, con las cabeceras añadidas a cada respuesta HTTP."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), *SECURITY_HEADERS]
            await send(message)

        await self.app(scope, receive, with_headers)


class Interface(StaticFiles):
    """Sirve la interfaz compilada, con index.html sin guardar en ninguna caché.

    Sin Cache-Control, el navegador puede reusar de su caché un index.html viejo sin preguntar
    (y con él el JS de antes, aunque ya no esté en dist) tras recompilar: se vería el panel de
    antes. Y con `no-cache` (revalidar), Chromium guarda la página entera en su back-forward
    cache al navegar a otra URL en la misma pestaña (Lab → Data, un enlace): el Lab de antes
    sigue vivo, con todos sus gráficos (cientos de MB cada uno; revisor-26). `no-store` evita
    las dos cosas: Atrás vuelve a cargar el panel, que se reabre con lo de la URL y lo guardado.
    Los assets llevan un hash en el nombre y pueden quedarse en caché.
    """

    @override
    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        if str(full_path).endswith(".html"):
            response.headers["Cache-Control"] = "no-store"
        return response


def check_range(name: str, value: float, low: float, high: float, unit: str = "") -> None:
    """Comprueba que el parámetro `name` de una petición vaya de `low` a `high`, ambos incluidos.

    :raises HTTPException: 400 si se sale, con el rango (y su unidad, `unit`) en el mensaje.
    """
    if not (low <= value <= high):
        raise HTTPException(400, f"{name} must be from {low} to {high}{unit}")


def parse_joins(text: str, period: str) -> list[pd.Timestamp]:
    """Las uniones de una petición ("1700000000,1700086400", segundos UTC), como instantes.

    Cada una tiene que ser un borde de periodo de `period`, y no más de `tpo.MAX_JOINS`.

    :raises HTTPException: 400 si no son números, no son segundos desde 1970 (de 0 a
        `MAX_JOIN_SECONDS`), no son bordes o son demasiadas.
    """
    if not text:
        return []
    parts = text.split(",")
    if len(parts) > tpo.MAX_JOINS:
        raise HTTPException(400, f"at most {tpo.MAX_JOINS} joins")
    try:
        values = [int(part) for part in parts]
    except ValueError:
        raise HTTPException(400, "joins must be instants in seconds, separated by commas") from None
    if not all(0 <= v <= MAX_JOIN_SECONDS for v in values):
        raise HTTPException(400, "joins must be seconds since 1970")
    joins = [pd.Timestamp(v, unit="s", tz="UTC") for v in values]
    wrong = [j for j in joins if not tpo.is_boundary(j, period)]
    if wrong:
        raise HTTPException(400, f"join {wrong[0].isoformat()} is not the start of a {period}")
    return joins


def grid_view(path: Path) -> dict[str, object] | None:
    """Reparte el run de rejilla de `path` como lo da `/grid`; None si no es de rejilla."""
    split, card = grid_pnl.shown(path)
    if not card:
        return None
    liquidated = bool(read_json(path / "run.json").get("liquidation"))
    return {
        "cycles": columns(split.cycles) if split else None,
        "lots": columns(split.lots) if split else None,
        "summary": clean(grid_pnl.summary(split, card, liquidated=liquidated)),
    }


def with_hold(equity: pd.DataFrame, path: Path, root: Path) -> pd.DataFrame:
    """Añade a la curva del run la del hold, en sus mismos instantes; nula sin ella.

    Hasta donde llega la curva del run: tras una liquidación, el gráfico no sigue.
    """
    hold, _ = hold_ref.shown(path, root)
    if hold is None:
        return equity.assign(**{hold_ref.COLUMN: math.nan})
    ts = equity.ts.dt.as_unit("ns")
    curve = hold.curve.assign(ts=hold.curve.ts.dt.as_unit("ns"))
    by_ts = curve.set_index("ts")[hold_ref.COLUMN]
    return equity.assign(**{hold_ref.COLUMN: ts.map(by_ts).to_numpy()})


def open_positions(path: Path) -> int | None:
    """Cuenta las posiciones de trades.parquet que siguen abiertas al final del run.

    None si el run no tiene la tabla o no guarda su columna `closed`. Una fila cuyo `closed` no
    sea un True (nulo, NaN, texto) cuenta como abierta: así sale el aviso de que la tabla no suma
    el Net PnL, en vez de darla por buena.
    """
    trades = path / "trades.parquet"
    if not trades.is_file() or "closed" not in pq.read_schema(trades).names:
        return None
    closed = pd.read_parquet(trades, columns=["closed"]).closed
    return sum(not (isinstance(v, bool | np.bool_) and v) for v in closed.astype(object))


def coverage_warnings(
    wanted: pd.DatetimeIndex, found: pd.DatetimeIndex, tf: str, hidden_fills: int
) -> list[str]:
    """Explica qué parte del run no se ve en este marco porque el catálogo no tiene sus velas."""
    missing = len(wanted.difference(found))
    if not missing:
        return []
    have = f"{found[0]:%Y-%m-%d %H:%M} to {found[-1]:%Y-%m-%d %H:%M} UTC"
    out = [f"the catalog lacks {missing} of the {len(wanted)} {tf} candles (it has {have})"]
    if hidden_fills:
        out.append(f"fills outside those candles, not shown: {hidden_fills}")
    return out


def is_run(path: Path) -> bool:
    """Dice si `path` es un run terminado.

    Los que empiezan por punto están a medio escribir (y así tampoco se sale de runs/ con `..`).
    """
    return not path.name.startswith(".") and (path / "run.json").is_file()


def columns(df: pd.DataFrame) -> dict[str, list]:
    """Pasa una tabla a listas por columna: instantes en ms UTC, y null donde falte el valor."""
    out = {}
    for name, col in df.items():
        if pd.api.types.is_datetime64_any_dtype(col):
            values = col.array.as_unit("ms").asi8.tolist()
        elif pd.api.types.is_integer_dtype(col):
            # Los enteros con nulo (Int64) pasarían a float: 4.0 en vez de 4. Sus nulos, abajo.
            values = col.astype(object).tolist()
        else:
            values = col.to_numpy().tolist()
        for i in col.isna().to_numpy().nonzero()[0]:
            values[i] = None
        out[str(name)] = values
    return out


def seconds(index: pd.DatetimeIndex) -> list[int]:
    """Instantes en segundos UTC, como los pide el gráfico."""
    return (index.as_unit("ns").asi8 // 10**9).tolist()


def read_json(path: Path) -> Any:  # noqa: ANN401 (un JSON: su forma la conoce quien lo lee)
    """Lee un JSON del run con los NaN e infinitos como null (el JSON estándar no los admite)."""
    return clean(json.loads(path.read_text()))


def clean(obj: object) -> object:
    """Cambia los NaN e infinitos de `obj` (dicts y listas anidados) por None, y fechas a ISO."""
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if isinstance(obj, pd.Timestamp):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: clean(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [clean(v) for v in obj]
    return obj


def reply(obj: object) -> Response:
    """Responde con JSON estricto (sin NaN).

    Sin pasar por el codificador de FastAPI, que es lento con series largas.
    """
    return Response(json.dumps(obj, allow_nan=False), media_type="application/json")
