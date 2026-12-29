"""Qué es cada métrica de `metrics.json`: nombre, grupo, explicación, unidad y formato.

También qué significa cada aviso del run, cada motivo de parada del grid y cada fila de la
procedencia del run, con sus avisos (`WARNINGS`, `STOP_REASONS`, `PROVENANCE`,
`PROVENANCE_WARNINGS`). Es el único sitio donde se describen. Nombres y grupos van en inglés, con
los del oficio, como toda la interfaz; la explicación (`help` y, en las fichas ya reescritas con
el esquema de docs/panel.md, `blocks`, `warn` y `related`), en español. El panel lo recibe por su
API (`/api/help`) y formatea con él, y el informe HTML usa `format_metric`;
`tests/test_backtest.py` falla si una métrica que se calcula no está aquí, o si aquí sobra una que
ya no se calcula. Las definiciones exactas, en docs/backtest.md.
"""

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal


@dataclass(frozen=True)
class Format:
    """Cómo se enseña un valor: multiplicado por `scale`, con `decimals` y seguido de `unit`.

    En en-US (5,950.91 USDC). `%` y `×` van pegados al número; las demás unidades, tras un
    espacio. `decimals` es None en los formatos que no son números (fecha, sí/no, texto).
    """

    unit: str = ""
    scale: float = 1
    decimals: int | None = 2


FORMATS = {
    "pct": Format(unit="%", scale=100),  # el valor es una fracción: 0.059 se ve 5.90%
    "usdc": Format(unit="USDC"),
    "price": Format(),
    "ratio": Format(),
    "prob": Format(decimals=3),  # una probabilidad, como en los papers: 0.950
    "times": Format(unit="×"),  # veces la equity
    "int": Format(decimals=0),
    "days": Format(unit="d", decimals=1),
    "minutes": Format(unit="min", decimals=0),
    "btc": Format(unit="BTC", decimals=5),
    "date": Format(decimals=None),  # ISO 8601; se ve en UTC, sin segundos
    "bool": Format(decimals=None),
    "text": Format(decimals=None),
}


@dataclass(frozen=True)
class Block:
    """Un bloque de una ficha de ayuda: título y un párrafo, filas etiqueta → significado o los dos.

    El título y el significado, en español; la etiqueta, un símbolo o un nombre de la interfaz (en
    inglés). Una fila que define algo lleva un tercero, su categoría ("fills"), que el panel pone en
    negrita al principio del significado, con sus dos puntos. El esquema, en docs/panel.md ("Las
    fichas de ayuda"); el panel lo pinta igual que los bloques de sus pestañas (`HelpBlock`,
    web/src/help.ts), y por /api/help cada fila llega como una lista de dos o de tres.
    """

    title: str
    text: str | None = None
    rows: tuple[tuple[str, str] | tuple[str, str, str], ...] = ()


@dataclass(frozen=True)
class Metric:
    """Una métrica: `kind` es una clave de FORMATS; `signed`, si se enseña con + delante.

    `glossary` es el término del glosario que amplía la explicación, tal como va en
    negrita (sin el punto final). Una ficha reescrita con el esquema de docs/panel.md lleva en
    `help` solo la línea de qué es, y el resto en `blocks`, `warn` (el "Ojo") y `related`; las aún
    sin reescribir, todo en `help`.
    """

    group: str
    label: str
    help: str
    kind: str
    signed: bool = False
    glossary: str | None = None
    blocks: tuple[Block, ...] = ()
    warn: str | None = None
    related: str | None = None


# Términos del cayiglosario que citan varias métricas.
NOTIONAL = "Nocional, margen y equity"
LIQUIDATION = "Margen de mantenimiento y liquidación"
IN_BAR = "Fills dentro de la vela"
WORST_PRICE = "Peor precio de la vela"
GRID_PROFIT = "Grid profit e Inventory PnL"
HOLD = "Referencia de hold"
TOLERANCE = "Stop loss, take profit y tolerancia"

# Métricas que solo traen los runs antiguos: se describen para leerlos, pero ya no se calculan.
LEGACY = {"liquidation_distance_min", "entries_over_leverage"}

# En el orden en que se enseñan, por grupos.
METRICS = {
    "start": Metric("Period", "Start", "Primer instante de la curva de equity.", "date"),
    "end": Metric("Period", "End", "Último instante de la curva de equity.", "date"),
    "days": Metric("Period", "Duration", "Días entre el inicio y el fin.", "days"),
    "total_return": Metric(
        "Performance",
        "Total return",
        "PnL neto sobre el capital inicial. Siempre sobre la equity, nunca sobre el nocional.",
        "pct",
        signed=True,
        glossary=NOTIONAL,
    ),
    "net_pnl": Metric(
        "Performance",
        "Net PnL",
        "Equity final menos capital inicial: lo ganado o perdido con todo descontado "
        "(comisiones, deslizamiento y funding).",
        "usdc",
        signed=True,
    ),
    "cagr": Metric(
        "Performance",
        "CAGR",
        "Rentabilidad anual compuesta: lo que daría un año entero al ritmo del run.",
        "pct",
        signed=True,
        warn="En runs de pocas semanas exagera mucho.",
    ),
    "capital": Metric(
        "Performance", "Initial capital", "Equity con la que empieza el run.", "usdc"
    ),
    "equity_end": Metric(
        "Performance", "Final equity", "Lo que vale la cuenta al acabar.", "usdc", glossary=NOTIONAL
    ),
    # Las cuatro siguientes no están en metrics.json: las calcula hold_ref.py al leer el run.
    "hold_return": Metric(
        "Performance",
        "Hold return",
        "Lo que da comprar el perp con toda la equity inicial, a 1x, en la primera vela y "
        "aguantar hasta el final; a 1x nunca se liquida.",
        "pct",
        signed=True,
        blocks=(
            Block("Incluye", "comisión y deslizamiento al entrar, y funding."),
            Block("Se ve", "la línea gris discontinua de la equity."),
        ),
        # El pesimismo, en el Ojo (docs/panel.md, "Las fichas de ayuda"); el "Para un grid
        # neutral…" de la vieja, en el glosario (Referencia de hold): no cabía en el tope.
        warn="El hold paga el funding en BTC, sin comisión ni deslizamiento: la vara queda un pelo "
        "más alta. No es la estrategia Hold, que se apalanca sola.",
    ),
    "price_return": Metric(
        "Performance",
        "Price return",
        "Cuánto cambió el precio del perp (≈ BTC al contado) del cierre de la primera vela del "
        "run al final del rango, sin funding ni comisiones. La diferencia con Hold return es el "
        "funding neto, pagado o cobrado, y lo que costó entrar (comisión y deslizamiento).",
        "pct",
        signed=True,
        glossary=HOLD,
    ),
    "excess_vs_hold": Metric(
        "Performance",
        "Excess vs hold",
        "Total return menos Hold return: cuánto mejor (o peor) le fue al run que comprar y "
        "mantener. Sin alfa ni beta a propósito: en una estrategia que vende volatilidad, como "
        "un grid, la recta que los da fabrica un alfa que no es talento.",
        "pct",
        signed=True,
        glossary=HOLD,
    ),
    "hold_check": Metric(
        "Performance",
        "Hold data",
        "Con qué datos se calculó el hold: los del catálogo de hoy, que deberían ser los que leyó "
        "el run.",
        "text",
        glossary=HOLD,
    ),
    "max_drawdown": Metric(
        "Risk",
        "Max drawdown",
        "La mayor caída de la equity desde un máximo anterior, en fracción del máximo. Se mide "
        "al cierre de cada barra: no ve lo que pasa dentro de la vela.",
        "pct",
        glossary=IN_BAR,
    ),
    "sharpe": Metric(
        "Risk",
        "Sharpe ratio",
        "Rentabilidad diaria media entre su volatilidad, anualizada (×√365, tasa libre de "
        "riesgo 0). Cuanto más alto, más rentabilidad por cada unidad de vaivén; por encima de "
        "1 es bueno, negativo pierde.",
        "ratio",
    ),
    "sortino": Metric(
        "Risk",
        "Sortino ratio",
        "Como el Sharpe, pero solo cuenta como riesgo la volatilidad de los días que pierden.",
        "ratio",
    ),
    "psr": Metric(
        "Risk",
        "PSR",
        "Probabilistic Sharpe Ratio: probabilidad de que el Sharpe verdadero sea mayor que 0, "
        "vistos los días que hay, su asimetría y su curtosis. No tiene en cuenta cuántas "
        "configuraciones se probaron: eso lo hace el DSR (`trials`).",
        "prob",
        glossary="PSR (Probabilistic Sharpe Ratio)",
    ),
    "daily_obs": Metric(
        "Risk",
        "Daily returns",
        "Días con rentabilidad con los que se calculan Sharpe, PSR, asimetría y curtosis.",
        "int",
    ),
    "daily_skew": Metric(
        "Risk",
        "Daily skewness",
        "Asimetría de las rentabilidades diarias: negativa si las pérdidas grandes son más "
        "frecuentes que las ganancias grandes (lo típico de un grid).",
        "ratio",
        signed=True,
        glossary="Asimetría y curtosis",
    ),
    "daily_kurtosis": Metric(
        "Risk",
        "Daily kurtosis",
        "Curtosis de las rentabilidades diarias, cruda: 3 en una normal. Por encima, días "
        "extremos más frecuentes que en una normal.",
        "ratio",
        glossary="Asimetría y curtosis",
    ),
    "underwater_max_days": Metric(
        "Risk",
        "Max time underwater",
        "El tramo más largo con la equity por debajo de su máximo anterior (el capital inicial "
        "cuenta como máximo). Un tramo que sigue abierto al final también cuenta.",
        "days",
    ),
    "underwater_share": Metric(
        "Risk",
        "Time underwater",
        "Fracción del tiempo con la equity por debajo de su máximo anterior.",
        "pct",
    ),
    "trades": Metric("Trades", "Trades", "Posiciones cerradas.", "int"),
    "win_rate": Metric(
        "Trades",
        "Win rate",
        "Operaciones ganadoras entre el total. Sola no dice nada: un grid acierta casi siempre y "
        "puede perder en una sola.",
        "pct",
    ),
    "profit_factor": Metric(
        "Trades",
        "Profit factor",
        "Beneficio bruto entre pérdida bruta de las operaciones. Por encima de 1, ganan más de "
        "lo que pierden; vacío si no hubo pérdidas.",
        "ratio",
    ),
    "expectancy": Metric(
        "Trades",
        "Expectancy",
        "PnL neto medio por operación, con comisiones, deslizamiento y el funding pagado "
        "mientras estaba abierta.",
        "usdc",
        signed=True,
    ),
    "expectancy_return": Metric(
        "Trades",
        "Expectancy (%)",
        "La esperanza sobre la equity al abrir cada operación.",
        "pct",
        signed=True,
    ),
    "trading_pnl": Metric(
        "Costs",
        "Gross PnL",
        "Lo ganado solo por el movimiento del precio, antes de costes y funding. Net PnL = "
        "Gross PnL − Fees − Slippage + Net funding.",
        "usdc",
        signed=True,
        glossary="Comisiones y rotación",
    ),
    "commissions": Metric(
        "Costs",
        "Fees",
        "Comisiones pagadas al exchange, maker o taker según la orden.",
        "usdc",
        glossary="Maker y taker",
    ),
    "slippage_paid": Metric(
        "Costs",
        "Slippage",
        "Lo pagado por llenar a peor precio que el de referencia en las órdenes a mercado y en las "
        "límites que cruzan al enviarse (`slippage_bps` de la config).",
        "usdc",
    ),
    "funding": Metric(
        "Costs",
        "Net funding",
        "Funding cobrado (+) o pagado (−) en total.",
        "usdc",
        signed=True,
        glossary="Funding",
    ),
    "funding_proxy": Metric(
        "Costs",
        "Proxy funding",
        "La parte del funding calculada con el de Binance, en los tramos sin historia de "
        "funding de Hyperliquid.",
        "usdc",
        signed=True,
        glossary="Proxy de datos",
    ),
    "funding_proxy_share": Metric(
        "Costs",
        "Proxy funding time",
        "Fracción del tiempo con funding en la que se usó el de Binance.",
        "pct",
        glossary="Proxy de datos",
    ),
    "leverage": Metric(
        "Exposure",
        "Leverage",
        "El máximo de la cuenta (config): nocional entre equity permitido al abrir.",
        "times",
        glossary=NOTIONAL,
    ),
    "time_in_market": Metric(
        "Exposure",
        "Time in market",
        "Fracción del tiempo con posición abierta.",
        "pct",
    ),
    "exposure_max": Metric(
        "Exposure",
        "Max exposure",
        "|Nocional| entre equity en su punto más alto: el apalancamiento efectivo máximo.",
        "times",
        glossary=NOTIONAL,
    ),
    "exposure_mean": Metric(
        "Exposure",
        "Avg exposure",
        "|Nocional| entre equity, de media en el tiempo, contando el tiempo sin posición.",
        "times",
        glossary=NOTIONAL,
    ),
    "exposure_mean_in_market": Metric(
        "Exposure",
        "Avg exposure in market",
        "La exposición media solo mientras hay posición.",
        "times",
        glossary=NOTIONAL,
    ),
    "entries_over_leverage": Metric(
        "Exposure",
        "Entries over leverage",
        "Solo en runs antiguos: las barras en que la posición creció y, al cierre, su exposición "
        "era mayor que el apalancamiento de la cuenta. Era la huella en la curva de una orden sin "
        "margen, cuando el simulador las dejaba pasar. Se retiró al ponerle la regla de "
        "Hyperliquid: la orden que no cabe se deniega al enviarla (Orders rejected for margin), y "
        "la cifra, medida con la equity ya mermada por lo que costó entrar o por lo que la "
        "posición perdía, contaba además entradas que Hyperliquid acepta.",
        "int",
        glossary=NOTIONAL,
    ),
    "orders_margin_rejected": Metric(
        "Exposure",
        "Orders rejected for margin",
        "Veces que el simulador denegó órdenes porque no cabían en el margen libre de la cuenta, "
        'como las rechazaría Hyperliquid ("Insufficient margin to place order."). Varias '
        "seguidas, sin ninguna aceptada entre medias, cuentan como una. Hold, SmaCross y "
        "GridNeutral se paran al recibir el rechazo, y con alguno el run no se congela. El motivo "
        "va en cada orden, en `reject_reason` de orders.parquet.",
        "int",
        glossary=NOTIONAL,
    ),
    "orders_margin_canceled": Metric(
        "Exposure",
        "Orders canceled for margin",
        "Órdenes límite que al ir a llenarse ya no cabían enteras en el margen de la cuenta: se "
        "llenaron en lo que cabía y el resto se canceló, como hace Hyperliquid (`marginCanceled`). "
        "Pasa, sobre todo, con un grid en cross que baja por su rango. Con alguna, el run no se "
        "congela hasta medir en testnet qué margen cuenta Hyperliquid al llenar. Lo cancelado va "
        "en cada orden, en `margin_canceled` de orders.parquet (BTC).",
        "int",
        glossary=NOTIONAL,
    ),
    "liquidation_distance_worst": Metric(
        "Liquidation",
        "Min liquidation distance (worst price)",
        "Lo más cerca que estuvo el precio de liquidar la posición, en fracción del precio, "
        "mirando el peor precio de cada vela de ejecución (el mínimo si larga, el máximo si "
        "corta), como el simulador al liquidar. Negativa si a ese precio liquidaba: el run se "
        "para, salvo si fue una posición que solo existió entre dos fills de una misma vela. "
        "Vacío si nunca hubo posición.",
        "pct",
        glossary=WORST_PRICE,
    ),
    "liquidation_distance_min": Metric(
        "Liquidation",
        "Min liquidation distance (at close)",
        "Solo en runs antiguos: la distancia mínima a la liquidación al cierre de cada vela. Una "
        "vela que rozaba la liquidación y cerraba lejos no aparecía; la sustituye Min "
        "liquidation distance (worst price).",
        "pct",
        glossary=WORST_PRICE,
    ),
    "liquidated": Metric(
        "Liquidation",
        "Liquidated",
        "Si el run acabó con una liquidación.",
        "bool",
        glossary=LIQUIDATION,
    ),
    "liquidation_ts": Metric(
        "Liquidation", "Liquidation time", "Instante de la liquidación.", "date"
    ),
    "liquidation_price": Metric(
        "Liquidation", "Liquidation price", "Precio al que se liquidó.", "price"
    ),
    "liquidation_backstop": Metric(
        "Liquidation",
        "Backstop",
        "Si la liquidación fue backstop: Hyperliquid se quedó con todo el margen.",
        "bool",
        glossary="Backstop",
    ),
    "execution_bar": Metric(
        "Execution",
        "Execution bar",
        "Velas con las que se simulan fills, funding y liquidación. 1m salvo que la config "
        "diga otra.",
        "text",
        glossary=IN_BAR,
    ),
    "coarse_execution": Metric(
        "Execution",
        "Coarse execution",
        "Marca los runs que no se ejecutaron en 1m: en ellos, lo de dentro de cada vela se "
        "aproxima peor.",
        "bool",
        glossary=IN_BAR,
    ),
    "unwatched_minutes": Metric(
        "Execution",
        "Unwatched minutes",
        "Barras de ejecución (minutos, en 1m) que faltan en el catálogo dentro de las barras de "
        "la estrategia del run: en ellas no se vigilan fills ni liquidación (en el modo de "
        "incubación, las que no ejecuta una vela más gruesa: Gap minutes not executed).",
        "minutes",
        glossary="Hueco honesto",
    ),
    "incubation": Metric(
        "Execution",
        "Incubation mode",
        "Marca los runs simulados en el modo de incubación, que no se niega por los minutos de "
        "1m que falten: los juzga la regla de huecos sellada en la congelada. Un backtest nunca "
        "va así, y no lleva esta cifra.",
        "bool",
        glossary="Hueco honesto",
    ),
    "gap_minutes_coarse": Metric(
        "Execution",
        "Gap minutes on coarser candles",
        "Solo en el modo de incubación. Minutos sin su vela de 1m que se ejecutaron con una vela "
        "más gruesa del catálogo, la más fina que cabe entera en el hueco (5m, 15m… hasta la de "
        "la estrategia): dentro de ella se llenan las límites que atraviesa y se vigila la "
        "liquidación contra su rango, como en cualquier barra de ejecución. Siguen contando "
        "como hueco para el tope de la incubación.",
        "minutes",
        glossary="Hueco honesto",
    ),
    "gap_closes_flat": Metric(
        "Execution",
        "Gap closes executed flat",
        "Solo en el modo de incubación. Cierres de la estrategia sin su vela de 1m y sin "
        "ninguna vela que quepa entera en el hueco y cierre ahí: se ejecutan con una barra "
        "plana al cierre de la barra de la estrategia. Las órdenes a mercado se llenan a ese "
        "cierre, pero lo que pasó dentro de esos minutos no se ve.",
        "int",
        glossary="Hueco honesto",
    ),
    "gap_minutes_unexecuted": Metric(
        "Execution",
        "Gap minutes not executed",
        "Solo en el modo de incubación. Minutos sin su vela de 1m que ninguna vela más gruesa "
        "ejecuta: ni fills ni vigilancia de liquidación. Son los bordes de un hueco que solo "
        "coge parte de una vela, y los tramos sin ninguna vela en el catálogo.",
        "minutes",
        glossary="Hueco honesto",
    ),
    "stops_filled": Metric(
        "Execution",
        "Stops filled",
        "Solo en runs con stops o takes. Órdenes stop que se llenaron, enteras o en parte: al "
        "dispararse o después, si pasaron de su tolerancia y el precio volvió.",
        "int",
        glossary=TOLERANCE,
    ),
    "takes_filled": Metric(
        "Execution",
        "Takes filled",
        "Solo en runs con stops o takes. Órdenes de take profit que se llenaron, enteras o en "
        "parte.",
        "int",
        glossary=TOLERANCE,
    ),
    "stops_missed": Metric(
        "Execution",
        "Stops past their tolerance",
        "Solo en runs con stops o takes. Stops (y takes) que se dispararon pero no se llenaron "
        "ahí, porque el precio ya había pasado de su límite de tolerancia: se quedan esperando en "
        "ella, y la posición sigue abierta hasta que el precio vuelve. Con muchos, la tolerancia "
        "es estrecha para lo que se mueve el precio.",
        "int",
        glossary=TOLERANCE,
    ),
    "stops_rejected": Metric(
        "Execution",
        "Stops rejected",
        "Solo en runs con stops o takes. Stops (y takes) que no se aceptaron al enviarlos: el "
        "precio ya había pasado de su disparo, no había posición que cerrar o el precio llevaba "
        "decimales de más. Si un stop sin aceptar, por lo que sea, deja la posición sin ninguno, "
        "el run falla y dice la causa y qué hacer.",
        "int",
        glossary=TOLERANCE,
    ),
    "coarse_stop_minutes": Metric(
        "Execution",
        "Minutes on coarse candles with stops",
        "Solo en runs con stops o takes. Minutos ejecutados con velas de más de 1m (las que "
        "ejecutan un hueco en la incubación, o todas si `execution_bar` no es 1m) en las que "
        "había algún stop o take puesto, o se envió uno al ver un fill suyo. Dentro de una vela "
        "así no se sabe el orden de los precios: se supone el peor de sus dos caminos, y aun así "
        "alguna vez sale mejor que minuto a minuto.",
        "minutes",
        glossary=IN_BAR,
    ),
    "coarse_stop_minutes_answered": Metric(
        "Execution",
        "Of them, with a stop sent inside",
        "De esos minutos, los de velas en que la estrategia envió un stop al ver un fill de la "
        "propia vela, o en que un stop saltó nada más enviarlo a su cierre. Es donde la vela "
        "gruesa más puede favorecer: el stop llega al cierre, y una posición que se abrió y se "
        "cerró dentro ya no está.",
        "minutes",
        glossary=IN_BAR,
    ),
    "coarse_stops_filled": Metric(
        "Execution",
        "Stops filled on coarse candles",
        "Órdenes stop que se llenaron, enteras o en parte, dentro de una vela de más de 1m.",
        "int",
        glossary=IN_BAR,
    ),
    "coarse_takes_filled": Metric(
        "Execution",
        "Takes filled on coarse candles",
        "Órdenes de take profit que se llenaron, enteras o en parte, dentro de una vela de más de "
        "1m.",
        "int",
        glossary=IN_BAR,
    ),
    "coarse_stops_pnl": Metric(
        "Execution",
        "Net PnL of those stops and takes",
        "Lo que realizaron esos fills: del precio medio de entrada al del fill, menos la comisión "
        "y el deslizamiento del propio fill. Sin la comisión de la entrada ni el funding.",
        "usdc",
        signed=True,
        glossary=IN_BAR,
    ),
    "stops_sent_on_fills": Metric(
        "Execution",
        "Stops sent on a fill inside a candle",
        "Solo en runs con stops. Stops que la estrategia envió por un fill de dentro de una vela "
        "de ejecución, también de 1m, o que pudo enviar por él, aunque luego se rechazaran o se "
        "cancelaran: todos los que salen mientras vive una posición que abrió, amplió o redujo un "
        "fill así, o hasta el cierre de la vela siguiente a cualquier otro, menos los enviados "
        "desde el `on_bar` de una vela externa. Cuentan los que responden a cualquier evento (una "
        "orden llena, cancelada o aceptada) y, tras el primer fill así, todos los de un reloj y "
        "los que responden a lo que él envió. En real, el stop vigilaría desde el fill; aquí no "
        "se sabe qué precios vinieron antes, y el run puede salir mejor de lo real. Con alguno, no "
        "se congela.",
        "int",
        glossary=IN_BAR,
    ),
    "first_stop_sent_on_fill": Metric(
        "Execution",
        "First of those stops",
        "Solo si hay alguno. El primero de esos stops: su orden, a qué hora salió, tras qué evento "
        "y cuál fue el último fill de dentro de una vela. Es lo que hay que cambiar en la "
        "estrategia para poder congelarla: enviarlo desde el `on_bar`.",
        "text",
        glossary=IN_BAR,
    ),
    "positions_without_their_stop": Metric(
        "Execution",
        "Positions without their stop",
        "Solo en runs con stops. Posiciones que acabaron sin ningún stop porque el suyo no se "
        "aceptó: se envió antes de que se abrieran (a la vez que su entrada límite, p. ej.) o con "
        "decimales de más, y nadie envió otro. En real operaría sin protección. Con alguna, no se "
        "congela. Si la posición sigue abierta tras el `on_bar` siguiente, el run falla.",
        "int",
        glossary=TOLERANCE,
    ),
    "first_position_without_its_stop": Metric(
        "Execution",
        "First of those positions",
        "Solo si hay alguna. El stop que no se aceptó: su orden, a qué hora salió, por qué, cuándo "
        "acabó la posición y cómo enviarlo bien.",
        "text",
        glossary=TOLERANCE,
    ),
    "round_trips_past_stop": Metric(
        "Execution",
        "Round trips past their stop",
        "Solo en runs con stops. Velas de ejecución, también de 1m, que abrieron y cerraron (o "
        "redujeron) una posición y además llegaron al stop que la estrategia envió al ver uno de "
        "esos fills. No se sabe qué fue antes: si el precio pasó primero por el stop, esa ida y "
        "vuelta no se cobró.",
        "int",
        glossary=IN_BAR,
    ),
    "round_trip_estimate": Metric(
        "Execution",
        "Round trip optimism (estimate)",
        "Una estimación de cuánto mejor de lo real salió el run por esas velas, y puede ser más. "
        "En cada una, lo que se cobró menos lo que habría dejado el stop saltando antes, con su "
        "deslizamiento y su comisión. Mira cada vela a su cierre y solo los stops que la "
        "estrategia llegó a enviar: no ve los que habría enviado si el precio hubiera ido en el "
        "otro orden, ni una liquidación en ese orden, ni lo que viene después.",
        "usdc",
        glossary=IN_BAR,
    ),
    "round_trip_estimate_share": Metric(
        "Execution",
        "Round trip optimism, on equity (estimate)",
        "La misma estimación, sobre la equity al cierre de cada vela y sumando las velas: se "
        "compara con la rentabilidad del run. Si es del mismo tamaño, el resultado no se puede "
        "creer. Que sea pequeña no lo garantiza: puede ser más.",
        "pct",
        glossary=IN_BAR,
    ),
    "isolated_turns": Metric(
        "Execution",
        "Isolated turns in one fill",
        "Solo si pasó alguna, y en isolated. Fills que cerraron la posición y abrieron la "
        "contraria de una vez. El simulador suelta el margen de la cerrada, le da a la nueva su "
        "margen inicial entero y cobra los costes al saldo. De 44 vistas en Hyperliquid, 21 "
        "cuadran exactas y 4, con el mark; 13 tenían algo más de margen, sin comprobar por qué, y "
        "a 6 se les quitó del margen la comisión de lo abierto, parece que por no tener saldo "
        "libre. Su precio de liquidación es aproximado.",
        "int",
        glossary=LIQUIDATION,
    ),
    "isolated_turns_margin": Metric(
        "Execution",
        "Worst turn: margin at stake (estimate)",
        "Solo con vueltas en isolated de un solo fill. De la peor de ellas, cuánto margen de menos "
        "tendría la posición nueva si la comisión de lo que abre saliera de él, como en 6 de las "
        "44 vistas en Hyperliquid. Es una estimación, no el resultado con esa regla.",
        "pct",
        glossary=LIQUIDATION,
    ),
    "isolated_turns_liq_bps": Metric(
        "Execution",
        "Worst turn: liquidation closer, bps (estimate)",
        "Lo mismo, en la liquidación: cuántos puntos básicos del precio se acercaría.",
        "ratio",
        glossary=LIQUIDATION,
    ),
    "isolated_turns_short": Metric(
        "Execution",
        "Turns short of balance",
        "Solo con vueltas en isolated de un solo fill. Cuántas se rechazaron o se recortaron por "
        "margen (también si no entró ninguna), o dejaron el saldo libre a cero. Ahí Hyperliquid "
        "pudo hacer otra cosa: llena algo más, y la comisión de lo que abre parece salir del "
        "margen.",
        "int",
        glossary=LIQUIDATION,
    ),
    "limits_skipped": Metric(
        "Execution",
        "Limits skipped",
        "Órdenes límite que una vela atravesó de lleno (ya esperaban antes de ella) y que el "
        "simulador dejó sin llenar; Hyperliquid las habría llenado. Es un vigía: el simulador "
        "llena todas las atravesadas (Nautilus 1.231 solo no lo hacía cuando una vela cruza "
        "varias del mismo lado) y debe dar siempre 0. Con alguna, es un fallo del simulador y el "
        "run no se congela.",
        "int",
        glossary=IN_BAR,
    ),
    "strategy_stopped": Metric(
        "Execution",
        "Strategy stopped",
        "Si la estrategia dejó de operar antes de acabar los datos porque le rechazaron o "
        "denegaron una orden, por cualquier motivo y no solo por margen (Hold y SmaCross; el "
        "grid tiene su propia parada).",
        "bool",
    ),
    "strategy_stop_reason": Metric(
        "Execution",
        "Strategy stop reason",
        "Por qué se paró la estrategia: `order rejected` u `order denied` y, tras los dos "
        'puntos, el motivo. Sin margen, el de Hyperliquid: "Insufficient margin to place '
        'order.". No reintenta la orden en cada barra. O `close not filled`, si el cierre de un '
        "giro de la SmaCross no dejó plana la posición.",
        "text",
    ),
    "strategy_stop_ts": Metric(
        "Execution", "Strategy stopped at", "Instante en que se paró la estrategia.", "date"
    ),
    "grid_lower": Metric("Grid", "Lower bound", "Precio del nivel más bajo.", "price"),
    "grid_upper": Metric("Grid", "Upper bound", "Precio del nivel más alto.", "price"),
    "grid_levels": Metric("Grid", "Levels", "Número de niveles del grid.", "int", glossary="Grid"),
    "grid_step": Metric("Grid", "Step", "Distancia de precio entre dos niveles.", "price"),
    "grid_qty": Metric("Grid", "Qty per level", "Tamaño de cada orden del grid.", "btc"),
    "grid_fills": Metric("Grid", "Fills", "Órdenes del grid que se llenaron.", "int"),
    "grid_round_trips": Metric(
        "Grid",
        "Round trips",
        "Fills del grid que reducen la posición: los ciclos contados como FILO (cada venta con la "
        "última compra abierta, o al revés). Casi siempre son los mismos que los de Grid profit, "
        "que empareja por niveles vecinos; lo que ganan, en Grid profit.",
        "int",
        glossary="Grid",
    ),
    # Las cinco siguientes no están en metrics.json: las calcula grid_pnl.py al leer el run.
    "grid_profit": Metric(
        "Grid",
        "Grid profit",
        "Lo que cobraron los ciclos del grid: cada compra con la venta del nivel de encima (o "
        "cada venta con la compra del de debajo), paso × cantidad menos las comisiones de las dos "
        "patas. Sin funding, que va aparte. Grid profit + Inventory PnL (+ Liquidation loss) + "
        'Net funding = Net PnL; si no cuadra, sale "not available".',
        "usdc",
        signed=True,
        glossary=GRID_PROFIT,
    ),
    "inventory_pnl": Metric(
        "Grid",
        "Inventory PnL",
        "Lo que hicieron las monedas que se quedaron sin pareja: desde su entrada hasta el cierre "
        "del stop o del fin de datos, o hasta el último precio si siguen abiertas, con sus "
        "comisiones y deslizamiento. Es la trampa del grid: los ciclos ganan poco y a menudo "
        'mientras el inventario puede perder mucho. No es el "Unrealized PnL" de Hyperliquid.',
        "usdc",
        signed=True,
        glossary=GRID_PROFIT,
    ),
    "liquidation_loss": Metric(
        "Grid",
        "Liquidation loss",
        "Solo si el run acabó liquidado: lo que hicieron los lotes que cerró la liquidación, "
        "desde su entrada hasta el precio de liquidación, con su comisión y deslizamiento. La "
        "backstop se queda además todo el margen que les quedaba; la de mercado no se queda nada "
        "más, y si la cuenta quedaría en negativo, devuelve esa parte (no se pierde más que el "
        "margen).",
        "usdc",
        signed=True,
        glossary=LIQUIDATION,
    ),
    "grid_breakdown_check": Metric(
        "Grid",
        "Breakdown check",
        "Si Grid profit, Inventory PnL, Liquidation loss y Net funding, calculados cada uno por su "
        "lado, suman el Net PnL del run (al medio céntimo).",
        "text",
        glossary=GRID_PROFIT,
    ),
    "grid_filo": Metric(
        "Grid",
        "Binance FILO",
        "El Grid profit que daría el grid de futuros de Binance, que empareja cada venta con la "
        "última compra abierta (FILO, según su FAQ: "
        "https://www.binance.com/en/support/faq/detail/f4c453bab89648beb722aa26634120c3). Solo "
        "sale cuando no coincide con el de niveles vecinos (el de OKX), que es el que vale: por "
        "un hueco de precio (una orden opuesta pendiente y otra llenada más lejos) o por compras "
        "y ventas en una misma vela, cuyo orden no se sabe.",
        "text",
        glossary=GRID_PROFIT,
    ),
    "grid_stopped": Metric(
        "Grid", "Stopped", "Si el grid se paró antes de acabar los datos.", "bool"
    ),
    "grid_stop_reason": Metric("Grid", "Stop reason", "Por qué se paró el grid.", "text"),
    "grid_stop_ts": Metric("Grid", "Stopped at", "Instante en que se paró el grid.", "date"),
}


@dataclass(frozen=True)
class Note:
    """Qué significa un aviso o un valor con código estable: nombre en inglés y explicación.

    Con el esquema de las fichas, como `Metric`: `help`, la línea de qué es, y el resto en
    `blocks`, `warn` y `related`.
    """

    label: str
    help: str
    glossary: str | None = None
    blocks: tuple[Block, ...] = ()
    warn: str | None = None
    related: str | None = None


# Avisos del run (`warnings` de run.json, cada uno {"code", "text"}), por su código. El texto va en
# inglés con las cifras del run; esto explica qué significa y qué hacer.
WARNINGS = {
    "grid_liquidation_before_stop": Note(
        "Liquidation before the stop",
        "Con todas las compras (o todas las ventas) del grid llenas, la posición se liquidaría "
        "antes de que el precio llegue al cierre en que pararía su stop (`stop_k` pasos fuera "
        'del rango): el stop no podría actuar. Es la "liquidación con el grid lleno" que '
        "Binance y OKX enseñan antes de arrancar un grid, estimada sin costes ni funding. Es una "
        "cota: supone llenos todos los niveles de un lado menos uno, como si el precio hubiera "
        "arrancado en el otro extremo; un grid que arranca dentro de su rango tiene menos de ese "
        "lado, y su liquidación cae en otro precio. Se arregla con menos apalancamiento, menos "
        "presupuesto o un rango más estrecho.",
        LIQUIDATION,
    ),
    "orders_margin_rejected": Note(
        "Orders rejected for margin",
        "El simulador denegó órdenes que no cabían en el margen libre de la cuenta, como las "
        "rechazaría Hyperliquid: abrir pide nocional / apalancamiento, y las órdenes a mercado se "
        "comprueban al cierre más un 0,5 %. Hold, SmaCross y GridNeutral se paran al recibir el "
        "rechazo, así que las cifras del run son las de una estrategia que dejó de operar. No se "
        "congela.",
        NOTIONAL,
    ),
    "orders_margin_canceled": Note(
        "Orders canceled for margin",
        "Alguna orden límite ya no cabía entera en el margen al ir a llenarse: se llenó en lo que "
        "cabía y el resto se canceló, como en Hyperliquid (`marginCanceled`). La estrategia "
        "recibe el fill y luego la cancelación; GridNeutral vuelve a poner el nivel y, si no "
        "cabe, se para. No se congela hasta medir en testnet qué margen cuenta Hyperliquid al "
        "llenar.",
        NOTIONAL,
    ),
    "limits_skipped": Note(
        "Limits skipped",
        "Una vela atravesó órdenes límite que ya esperaban y el simulador no las llenó; "
        "Hyperliquid sí. No debería pasar: el simulador llena todas las atravesadas, y esto es un "
        "fallo suyo. Las cifras del run no son las del exchange, y el run no se congela.",
        IN_BAR,
    ),
    "coarse_execution": Note(
        "Coarse execution",
        "El run se ejecutó con barras más gruesas que 1m: fills, funding y liquidación solo se "
        "comprueban al cierre de cada barra, y lo que pasa dentro de ella se aproxima.",
        IN_BAR,
    ),
    "limits_on_strategy_bars": Note(
        "Limits filled on strategy bars",
        "Las órdenes límite se llenaron con las mismas barras con las que decide la estrategia. "
        "Dentro de una barra no se sabe en qué orden tocó el precio cada nivel, así que los fills "
        "pueden salir mejor de lo que serían. Se arregla con `execution_bar = '1m'`.",
        IN_BAR,
    ),
    "high_leverage_coarse": Note(
        "High leverage on coarse bars",
        "Con apalancamiento alto, una liquidación puede ocurrir dentro de una barra gruesa sin "
        "verse en su cierre, si el precio vuelve. Se arregla con `execution_bar = '1m'`.",
        LIQUIDATION,
    ),
    "gap_execution": Note(
        "Gaps in the execution bars",
        "Solo en el modo de incubación: al run le faltan velas de 1m. Cada hueco se ejecutó con "
        "la vela más fina del catálogo que cabe entera en él, como cualquier barra de ejecución "
        "(límites atravesadas, liquidación contra su rango); en los cierres de la estrategia "
        "que ninguna cubre, con una barra plana a su cierre; y lo demás no se ejecutó. El texto "
        "da cuántos minutos de cada. Dentro de una vela más gruesa vale lo de cualquier barra: "
        "no se sabe si el precio subió primero o bajó primero, se calculan los dos caminos y "
        "cuenta el que deja menos equity; una liquidación llena antes las límites que el precio "
        "cruzó por él y, si la vela llegó al precio del backstop, cuenta como de backstop, "
        "aunque con el 1m quizá no lo fuera. Casi siempre sale igual o peor que el 1m, pero no es "
        "una garantía: puede salir mejor si el precio hizo dentro un camino más enredado que esos "
        "dos, o si la estrategia respondió a un fill de esa misma vela. "
        "Cuanto más fina la vela, menos se supone. Todos cuentan como hueco para el tope de la "
        "incubación, que es lo que decide si tiene veredicto.",
        "Hueco honesto",
    ),
    "isolated_turns": Note(
        "Isolated turns in one fill",
        "Algún fill cerró una posición aislada y abrió la contraria de una vez. El simulador le da "
        "a la nueva su margen inicial entero y cobra los costes al saldo. Es lo que cuadra en 25 "
        "de las 44 vistas en Hyperliquid (21 exactas y 4 con el mark). De las demás, 13 tenían "
        "algo más de margen, sin comprobar por qué, y a 6 se les quitó del margen la comisión de "
        "lo abierto, parece que por no tener saldo libre: su liquidación puede quedar algo más "
        "cerca o más lejos. Se evita cerrando primero y abriendo después, con dos órdenes.",
        LIQUIDATION,
    ),
    "isolated_turns_short": Note(
        "Isolated turns short of balance, or a liquidation",
        "El run dio la vuelta a una posición aislada de un solo fill y, además, se liquidó o "
        "alguna de esas vueltas se rechazó, se recortó por margen o dejó el saldo libre a cero. "
        "Ahí es donde la otra regla (la comisión de lo que abre, contra el margen de lo nuevo) "
        "puede cambiar el resultado de verdad. El texto da el margen de menos y lo que se acerca "
        "la liquidación, pero con una liquidación el resultado puede cambiar mucho más que esas "
        "cifras. Si la única vuelta del run se rechazó, no hay cifras: cerrar con una orden y "
        "abrir con otra lo evita.",
        LIQUIDATION,
    ),
    "round_trips_past_stop": Note(
        "Round trips past their stop",
        "Alguna vela, también de 1m, abrió y cerró (o redujo) una posición y además llegó al stop "
        "que la estrategia envió al ver uno de esos fills. Con una vela no se sabe el orden: si el "
        "precio pasó antes por el stop, la ida y vuelta no se cobró. El texto da cuántas y una "
        "estimación de lo que eso mejoró el run, que puede ser más: no ve los stops que la "
        "estrategia habría enviado con los precios en el otro orden, ni una liquidación en él, ni "
        "lo que vino después. Le pasa a un grid con los niveles o el stop muy pegados: se arregla "
        "separándolos hasta que un minuto no los cruce a la vez. Compara la estimación con la "
        "rentabilidad del run.",
        IN_BAR,
    ),
    "position_without_its_stop": Note(
        "A position without its stop",
        "Una posición se abrió y se cerró sin ningún stop, porque el que la estrategia le envió no "
        "se aceptó. El texto dice cuál, por qué y cómo enviarlo. En real, esa posición iría sin "
        "protección: el run no se congela.",
        TOLERANCE,
    ),
    "stops_on_candles": Note(
        "Stops and takes triggered by the candle",
        "Sale en todo run que envía stops o takes. En Hyperliquid los dispara el mark; aquí, la "
        "vela de ejecución. En los stops casi siempre coinciden; en los takes, el 12 % de los "
        "primeros toques fueron sin el mark, y ese beneficio no existió. El stop se llena peor que "
        "su disparo, con un deslizamiento medido en cinco semanas y un crash: en otro, puede ser "
        "más. Y dentro de una vela solo se miran dos caminos, subir antes o bajar antes: si el "
        "precio fue en zigzag, el run puede salir mejor de lo real.",
        TOLERANCE,
    ),
    "stops_on_coarse_candles": Note(
        "Stops or takes on coarse candles",
        "Había stops o takes puestos en velas de ejecución de más de 1m: las de un hueco en la "
        "incubación, o todas si `execution_bar` no es 1m. Dentro de una vela así se supone el peor "
        "de sus dos caminos, y casi siempre sale igual o peor que minuto a minuto, pero no es una "
        "garantía, sobre todo si la estrategia envió un stop al ver un fill de la misma vela. El "
        "texto da los minutos, cuántos stops y takes se llenaron ahí y su PnL neto (del precio "
        "medio de entrada al fill, menos la comisión y el deslizamiento de ese fill). Solo "
        "informa: no cambia ningún veredicto.",
        IN_BAR,
    ),
}

# Motivos de parada del grid (`grid_stop_reason`) y de Hold y SmaCross (`strategy_stop_reason`),
# por su código: el valor es el código, o el código y, tras ": ", el detalle que da Nautilus.
STOP_REASONS = {
    "out of range": Note(
        "Out of range",
        "El precio cerró a más de `stop_k` pasos fuera del rango del grid: el grid cancela sus "
        "órdenes y cierra la posición a mercado.",
        "Grid",
    ),
    "order rejected": Note(
        "Order rejected",
        "El exchange rechazó una orden por algo que no es post-only (el detalle va tras los dos "
        "puntos). La estrategia se para en vez de reintentar, para no tapar un fallo.",
    ),
    "order denied": Note(
        "Order denied",
        "Una orden se denegó antes de llegar al exchange (el detalle va tras los dos puntos): "
        "por el control de riesgo de Nautilus o, en el backtest, porque Hyperliquid la "
        'rechazaría por falta de margen ("Insufficient margin to place order."). La '
        "estrategia se para, como con un rechazo.",
    ),
    "close not filled": Note(
        "Close not filled",
        "La SmaCross, al dar la vuelta, envía el cierre y espera a que se llene para entrar al "
        "otro lado. Si en la barra siguiente la posición sigue abierta, se para: no entra tarde "
        "con un precio viejo ni vuelve a cerrar. En el backtest no pasa (la orden a mercado se "
        "llena entera en el instante); en live, con una orden cortada.",
    ),
}

# Resultado de la comprobación del reparto del grid (`grid_breakdown_check`), por su código.
BREAKDOWN_CHECKS = {
    "ok": Note(
        "OK",
        "Grid profit + Inventory PnL (+ Liquidation loss) + Net funding suman el Net PnL del run.",
        GRID_PROFIT,
    ),
    "does not add up": Note(
        "Does not add up",
        "Las líneas, calculadas cada una por su lado, no suman el Net PnL del run (cuánto falta, "
        'tras los dos puntos). Por eso salen como "not available": algo del emparejado no '
        "entiende este run, y repartir el resto a ojo escondería el fallo.",
        GRID_PROFIT,
    ),
    "unchecked": Note(
        "Unchecked",
        "No se puede repartir o comprobar el run (el motivo, tras los dos puntos), y no se dan "
        "cifras: una liquidación en cross que deja la cuenta a cero (depende del balance de "
        "antes, que el run no guarda); una límite que no está en ningún nivel (sin nivel no se "
        "sabe con qué emparejarla, y el cuadre no lo vería: cuadra con cualquier reparto); una "
        "cifra del run que no es un número; o una tabla vacía o incompleta.",
        GRID_PROFIT,
    ),
}

# Lo que daría Binance (`grid_filo`), por su código.
FILO_NOTES = {
    "ambiguous": Note(
        "Ambiguous",
        "En una misma vela hubo compras y ventas de la rejilla, y el run no sabe en qué orden se "
        "llenaron: con FILO, la cifra depende de ello. Salen las dos, con las compras primero y "
        "con las ventas primero; el Grid profit de niveles vecinos no depende del orden.",
        GRID_PROFIT,
    ),
    "not available": Note(
        "Not available",
        "El run no se pudo repartir (el motivo, en Breakdown check), así que tampoco se sabe qué "
        "daría FILO.",
        GRID_PROFIT,
    ),
}

# Con qué datos se calculó la referencia de hold (`hold_check`), por su código.
HOLD_CHECKS = {
    "ok": Note(
        "OK",
        "El hold se calculó con los mismos datos que leyó el run: su huella coincide.",
        HOLD,
    ),
    "data changed": Note(
        "Data changed",
        "Los datos del catálogo de dentro del run ya no son los que leyó: la huella "
        "`data_read_sha256` no coincide o, en los runs de antes de ella, el catálogo tiene otras "
        "velas en su tramo. El hold sale con los de hoy, y puede no ser comparable. Repetir el "
        "run lo arregla, y cuenta como una prueba más.",
        HOLD,
    ),
    "unknown data": Note(
        "Unknown data",
        "El run es de antes de que se guardara la huella de lo que leyó. El catálogo tiene las "
        "mismas velas en su tramo, pero no se sabe si sus precios o su funding son los que usó.",
        HOLD,
    ),
    "not available": Note(
        "Not available",
        "No se pudo calcular el hold (el motivo, tras los dos puntos): por ejemplo, el catálogo "
        "ya no tiene las velas o el funding del run.",
        HOLD,
    ),
}

# Métricas de texto cuyo valor empieza por un código con explicación.
VALUE_NOTES = {
    "hold_check": HOLD_CHECKS,
    "grid_stop_reason": STOP_REASONS,
    "strategy_stop_reason": STOP_REASONS,
    "grid_breakdown_check": BREAKDOWN_CHECKS,
    "grid_filo": FILO_NOTES,
}

# Las filas de la sección Provenance de la ficha: con qué código se hizo el run (`git` y
# `versions` de run.json), en el orden en que se enseñan.
PROVENANCE = {
    "commit": Note(
        "Commit",
        "El commit de git con que se lanzó el run (sus 8 primeros caracteres). Con él se recupera "
        "el código: `git checkout <commit>`. 'unknown': el run no guardó el estado de git.",
        "Run",
    ),
    "dirty": Note(
        "Uncommitted changes",
        "Si el repo tenía cambios sin commitear al lanzar el run: entonces el código era el del "
        "commit más esos cambios. Los de archivos con seguimiento se guardan en `git.diff` del "
        "run; de los archivos nuevos sin seguimiento, solo el nombre, así que esos no se pueden "
        "recuperar. Si tocaban el simulador, lo dice un aviso arriba.",
    ),
    "nautilus_trader": Note(
        "Nautilus",
        "Versión de NautilusTrader, el motor del backtest. Al subirla pueden cambiar los fills y "
        "con ellos el resultado: compara runs de la misma versión, o repite el viejo.",
    ),
    "python": Note("Python", "Versión de Python con que se ejecutó el run."),
}

# Avisos de la procedencia, por su código (panel/provenance.py): cuando los cambios sin commitear
# tocaban el simulador, que es lo que mueve el resultado, o cuando no se sabe qué código era.
PROVENANCE_WARNINGS = {
    "code_unknown": Note(
        "Code unknown",
        "El run no dice con qué código se hizo: no guardó el estado de git o, con cambios sin "
        "commitear, le falta su `git.diff`. No se puede saber si el simulador era el de ahora ni "
        "el de otro run: no lo compares a ciegas. Si importa, repítelo con el código de ahora: "
        "`uv run python -m cayiforge.backtest run runs/<run>/config.json`.",
        "Run",
    ),
    "uncommitted_simulator_changes": Note(
        "Uncommitted simulator changes",
        "Al lanzar el run había cambios sin commitear en el código que mueve el resultado (el "
        "simulador, las estrategias o las dependencias de `uv.lock`): el resultado sale de un "
        "código que no está en ningún commit, y al compararlo con otro run el código no era el "
        "mismo. Los cambios sí se guardaron: con `git checkout <commit>` y `git apply "
        "runs/<run>/git.diff` se recupera. Los cambios en docs, tests o la interfaz no avisan; "
        "qué cuenta, en `SIMULATOR` (backtest/simulator.py).",
        "Diff",
    ),
    "untracked_simulator_files": Note(
        "Untracked simulator files",
        "Al lanzar el run había archivos del simulador o de las estrategias que git no seguía, y "
        "de ellos solo se guardó el nombre: el código que dio este resultado no se puede "
        "recuperar. Desconfía de sus cifras y, si importan, repítelo con el código de ahora: "
        "`uv run python -m cayiforge.backtest run runs/<run>/config.json`.",
        "Sin seguimiento (untracked)",
    ),
}


FAMILY = "Prueba y familia"
# Cuándo repetir una prueba no suma M: lo dicen las ayudas de las comprobaciones de
# `freeze` que piden repetir un run.
SAME_TRIAL = (
    " Repetirlo solo es la misma prueba, y no suma M, con la misma `trial_key`: los mismos días "
    "(con el `start` pedido y el `end` donde acabó), el mismo código de la estrategia y los "
    "mismos parámetros resueltos. Si no, es una prueba nueva: M sube y el resultado viejo sigue "
    "contando."
)
DSR = "DSR (Deflated Sharpe Ratio)"
FREEZE = "Congelar"

# La vista de pruebas del panel (/api/trials): sus cifras, cada comprobación de `freeze` por su
# código (freeze.trial_checks y registry_checks) y el estado de cada familia.
TRIALS = {
    "registry": Note(
        "Trials registry",
        "El registro de pruebas: cada backtest lanzado y su resultado, en `trials/trials.jsonl` "
        "del worktree principal, común a todos. Lo apunta cualquier backtest, también los de los "
        "agentes; esta vista solo lo lee y no lo crea si no existe.",
        FAMILY,
    ),
    "once": Note(
        "Not frozen yet",
        "Una prueba se congela una sola vez (Cayi, nov-2026): dos congeladas serían dos "
        "incubaciones del mismo experimento, con dos sellos de tiempo distintos, y la segunda "
        "podría elegir a posteriori cuándo empieza la suya. Ya congelada, la juzga su incubación. "
        "Una congelada cuya incubación acabó sin veredicto por huecos no cuenta: sigue en la "
        "lista, y su prueba se puede congelar otra vez (Not incubated before).",
        FREEZE,
    ),
    "incubated": Note(
        "Not incubated before",
        "Una prueba que ya vio su incubación no se congela otra vez (Cayi, Inc-10): si tras un "
        "suspenso, o a mitad con mala pinta, bastara revertir y congelar de nuevo, cada intento "
        "sería otra tirada del mismo experimento. Se mira cada vez que la prueba se congeló (los "
        "eventos `freeze` del registro, aunque la congelada ya no esté en git) y cómo acabó, en la "
        "cadena de la incubación. Solo dejan congelar otra vez dos finales: que no llegara a "
        "arrancar, o que los huecos la dejaran sin veredicto (`void`: faltaban más minutos de los "
        "que admite su regla, un fallo del grabador que no dice nada de la estrategia). En los dos "
        "casos el intento anterior va sellado dentro de la congelada nueva. Con un `void` reciente "
        "pide antes una foto del registro (scripts/snapshot-registry.sh): sin ella, esa línea se "
        "podría editar sin rastro.",
        FREEZE,
    ),
    "checkout": Note(
        "Panel code",
        "Este panel corre el código de otro checkout (un carril), no el del worktree principal: "
        "juzga el simulador y las estrategias con ese código, y `freeze`, en el principal, con el "
        "suyo. Si un carril tocó alguno, lo que dice aquí y lo que diría `freeze` no coinciden.",
        FREEZE,
    ),
    "chain": Note(
        "Registry chain",
        "Cada línea del registro lleva el hash de la anterior. Si una se edita o se borra, la "
        "cadena se rompe: podría faltar una prueba y el listón no sería de fiar, así que `freeze` "
        "se niega.",
    ),
    "snapshot": Note(
        "Registry snapshot",
        "La foto del registro en la rama `registro` (scripts/snapshot-registry.sh), que el push "
        "lleva a GitHub. El registro tiene que empezar, byte a byte, por el de la foto: si no, se "
        "truncó, se editó o se restauró de una copia vieja, y le pueden faltar pruebas. Antes de "
        "la primera congelada es su única ancla, así que sin foto no se congela.",
    ),
    "returns": Note(
        "Returns with their launch",
        "Cada prueba con resultado deja sus rentabilidades en `trials/returns/`, y su lanzamiento "
        "se apunta antes. Unas rentabilidades sin lanzamiento son pruebas que el registro perdió "
        "(truncado o restaurado de una copia vieja): se recuperan sus líneas de la copia apartada "
        "al restaurar. Apartarlas bajaría M, así que solo se hace consultando a Cayi.",
    ),
    "returns_kept": Note(
        "Returns kept",
        "Las rentabilidades que lee el juicio tienen que estar en `trials/returns/`: las del "
        "último resultado de cada prueba (para N^ y para comparar la candidata) y todas las de "
        "las familias de demostración (con ellas se reconoce la copia de una demo por sus "
        "rentabilidades diarias). Sin una, esa copia se congelaría. Se restauran de la última "
        "foto (la rama `registro` guarda `returns/`) o, si no está en ninguna, se repite la "
        "prueba; si es de una demo, consultando antes a Cayi.",
    ),
    "tail": Note(
        "Registry tail",
        "Cada congelada guarda la cabeza del registro con que se juzgó. Si el registro ya no la "
        "contiene, se truncó, se borró o se restauró de una copia vieja, y le pueden faltar "
        "pruebas: hay que restaurarlo entero.",
    ),
    "demo": Note(
        "Not a demo family",
        "Una familia de demostración (hoy, `panel-demo`) lanza runs reales para ver en el panel "
        "algo concreto, como una liquidación o el stop de un grid, con parámetros elegidos mirando "
        "los datos (Cayi, 2026-11-23). Sus pruebas cuentan en el registro, pero su DSR no "
        "significa nada: nunca se congela, y el aviso de copia de otra familia no la tiene en "
        "cuenta. En ella solo se lanzan las configs de `configs/demo/`, tal como están en git.",
        FAMILY,
    ),
    "status": Note(
        "Ended ok",
        "Solo se congela un run que acabó `ok`. Una liquidada cuenta como prueba (es un resultado "
        "real), pero no se congela.",
    ),
    "source": Note(
        "Launched from its TOML",
        "Un run repetido desde el `config.json` de otro lleva los parámetros ya resueltos: un grid "
        "se incubaría con el rango que calculó con los datos de entonces. Se repite desde el TOML "
        "y se congela ese." + SAME_TRIAL,
    ),
    "family": Note(
        "Highest M, and not a demo trial",
        "Una prueba que cuentan varias familias se congela solo en la de M de congelar más alta "
        "(con empate, la de más varianza): nunca se juzga con la M pequeña de una familia nueva. "
        "Y si una de ellas es de demostración, o una de demostración lanzó su misma config "
        "(estrategia, parámetros, instrumento, intervalo, `start`, `end` y cuenta, con el código "
        "que tuviera entonces la estrategia), no se congela en ninguna (Cayi, 2026-11-26): sus "
        "parámetros se eligieron mirando los datos, se llame como se llame la familia que la "
        "relance. Tampoco si tiene las mismas rentabilidades diarias que un resultado de una demo "
        "(las mismas fechas y valores, sin tolerancias y sin contar las series todo ceros; Cayi, "
        "Dk-2): simula lo mismo, la pida como la pida.",
        FAMILY,
    ),
    "git": Note(
        "Strategy in git",
        "El código de la estrategia tiene que estar en git en este checkout: si no, lo congelado "
        "apuntaría a un código que nadie más puede repetir.",
    ),
    "catalog": Note(
        "Real catalog",
        "Se congela solo lo simulado con `data/catalog` del worktree principal, no con un catálogo "
        "de prueba (que no entra en la prueba, así que su resultado sustituiría al de verdad)."
        + SAME_TRIAL
        + " Y, sobre su otro catálogo, deja a su familia sin poder congelar.",
    ),
    "family_catalog": Note(
        "Real catalog in the family",
        "El listón del DSR sale de la varianza entre las pruebas de la familia, con el resultado "
        "que cuenta de cada una (hoy, el último). Si el de alguna otra prueba salió de un "
        "catálogo que no es `data/catalog` del worktree principal (uno de prueba), el listón no "
        "es el de los datos de verdad, y no se congela (Cayi, Reg-1, 2026-11-27). Se repiten esas "
        "pruebas sobre el catálogo de verdad, sobre los mismos días (el `start` pedido y el `end` "
        "donde acabó cada una) y con el mismo código de la estrategia: solo así son las mismas y "
        "no suman M. Con la estrategia cambiada o, en un grid, con otro rango resuelto (sale de "
        "los días previos a `start`, que en el otro catálogo podían ser otros), son pruebas "
        "nuevas: suben M y la del catálogo de prueba sigue contando para siempre, así que la "
        "familia no se congela. Al lanzar sobre otro catálogo, un aviso lo dice.",
        DSR,
    ),
    "assumptions": Note(
        "Default simulator assumptions",
        "Deslizamiento, colchón de envío, barras de ejecución…: no son parte de la prueba, así "
        "que solo se congela con los de por defecto (Cayi, nov-2026). Si no, repetir sin "
        "deslizamiento dejaría congelar la versión optimista. Las reglas de Hyperliquid "
        "(comisiones, apalancamiento máximo…) se miran aparte." + SAME_TRIAL + " Y, con sus otros "
        "supuestos, deja a su familia sin poder congelar.",
    ),
    "family_assumptions": Note(
        "Default assumptions in the family",
        "El listón del DSR sale de la varianza entre las pruebas de la familia, con el resultado "
        "que cuenta de cada una (hoy, el último). Si el de alguna otra prueba se simuló con otros "
        "supuestos que los de por defecto (sin deslizamiento, otras barras de ejecución…), el "
        "listón no es el de la versión pesimista, y no se congela (Cayi, Au-9-c, 2026-11-24). Se "
        "repiten "
        "esas pruebas con los de por defecto, sobre los mismos días (el `start` pedido y el `end` "
        "donde acabó cada una: su `window` en el registro o, en las antiguas, "
        "`runs/<id>/config.json`) y con el mismo código de la estrategia: solo así son las mismas "
        "y no suman M. Con el rango abierto y el catálogo crecido, o con la estrategia cambiada, "
        "son pruebas nuevas: suben M y la vieja sigue contando, así que la familia sigue sin "
        "poder congelar. Ojo: quitar `venue` de ese config.json no da los de por defecto sino los "
        "heredados (sin slippage, tasa fija). Si solo resultados anteriores usaron otros, basta "
        "el aviso de la familia.",
        DSR,
    ),
    "rules": Note(
        "Today's Hyperliquid rules",
        "Las reglas oficiales de Hyperliquid (comisiones del nivel 0, apalancamiento máximo, "
        "margen de mantenimiento y lote) salen de una tabla con fecha, y cada run apunta la fila "
        "con que se simuló. La candidata se congela siempre con las que rigen hoy, también si las "
        "suyas eran más duras (Cayi, Cand-1 = a, 2026-12-17): son las que se sellan y con las "
        "que se juzga su incubación." + SAME_TRIAL + " Y, si sus reglas eran más baratas que las "
        "de hoy, deja a su familia sin poder congelar.",
    ),
    "family_rules": Note(
        "Rules as hard as today's in the family",
        "Cuando Hyperliquid cambia una regla, las pruebas de la familia simuladas con reglas "
        "iguales o más duras que las de hoy siguen fijando el listón del DSR (con un aviso de la "
        "familia): salieron igual o peor de lo que saldrían hoy. Las de reglas más baratas hay "
        "que repetirlas, y hasta entonces no se congela (Cayi, Fam-1 = b, 2026-12). Más dura: "
        "comisiones y mantenimiento iguales o más altos, apalancamiento máximo igual o más bajo y "
        "el mismo lote; un cambio mixto, otro lote o unas reglas que no constan cuentan como más "
        "baratas. Se repiten con las de hoy, sobre los mismos días (el `start` pedido y el `end` "
        "donde acabó cada una) y con el mismo código de la estrategia: solo así son las mismas y "
        "no suman M. Si no, son pruebas nuevas: suben M y la vieja sigue contando, así que la "
        "familia sigue sin poder congelar.",
        DSR,
    ),
    "simulator": Note(
        "Current simulator",
        "El resultado se calculó con el simulador de ahora. Si cambió, hay que repetir el run y "
        "congelar el nuevo." + SAME_TRIAL + " El código de las estrategias entra en el hash del "
        "simulador: si lo que cambió fue el de esta, es otra prueba.",
    ),
    "failures": Note(
        "No failed simulation unrepeated",
        "Ningún run de la familia falló al simular sin repetirse después con resultado, en la "
        "misma familia y sobre los mismos datos (el catálogo del fallo o el de verdad, no uno de "
        "prueba): la misma prueba, o la misma config pedida sobre los mismos días (los que "
        "corrió el fallo, no el inicio y el fin pedidos, que no se comparan), aunque haya "
        "cambiado el código de la estrategia. Un fallo no cuenta en M: si era de los peores, el "
        "listón saldría más bajo. Los fallos al preparar (la config o los datos) no cuentan; los "
        "de antes de apuntar la fase, sí, salvo que esa config vuelva a fallar al preparar con el "
        "mismo error. Se desbloquea relanzando esa config; si el catálogo ha crecido, con el "
        "inicio y el fin puestos a los días del fallo.",
        DSR,
    ),
    "limits": Note(
        "No limits skipped",
        "El run no dejó sin llenar ninguna límite que una vela atravesara (`limits_skipped` = 0). "
        "El simulador las llena todas, como Hyperliquid: si dejó alguna, es un fallo suyo, sus "
        "cifras no son las del exchange y no se congela; si es de antes de la métrica, hay que "
        "repetirlo." + SAME_TRIAL,
        IN_BAR,
    ),
    "margin": Note(
        "No order rejected for margin",
        "Al run no se le rechazó ninguna orden por falta de margen (`orders_margin_rejected` = "
        "0). Si se le rechazó alguna, la estrategia se paró y sus cifras son las de una "
        "estrategia que dejó de operar: no se congela (Cayi, 2026-11-25), sea un grid, Hold o "
        "SmaCross. Si el resultado es de antes de apuntar la cifra, hay que repetirlo."
        + SAME_TRIAL,
        NOTIONAL,
    ),
    "margin_canceled": Note(
        "No order canceled for margin",
        "Al run no se le canceló ninguna límite por margen al ir a llenarse "
        "(`orders_margin_canceled` = 0). Si se le canceló alguna, se llenó en lo que cabía, como "
        "en Hyperliquid, pero qué margen cuenta Hyperliquid en ese instante está sin medir: no se "
        "congela hasta medirlo en testnet (Cayi, 19b-1 = a). Si el resultado es de antes de "
        "apuntar la cifra, hay que repetirlo." + SAME_TRIAL,
        NOTIONAL,
    ),
    "stops_on_fills": Note(
        "No stop sent on a fill inside a candle",
        "La estrategia no envió ningún stop al ver un fill de dentro de una vela, tampoco de 1m "
        "(`stops_sent_on_fills` = 0). Con una vela no se sabe si el precio pasó por ese stop antes "
        "o después de los demás fills, y el run puede salir mejor de lo real sin que se sepa "
        "cuánto: no se congela, tampoco si el stop se rechazó o se canceló. Cuenta también, y a "
        "veces de más, todo stop que salga mientras viva una posición que abrió, amplió o redujo "
        "un fill así, o hasta el cierre de la vela siguiente a cualquier otro, si no es desde el "
        "`on_bar` de una vela externa: al ver otra orden cancelada o aceptada, o en el `on_bar` de "
        "velas que construye Nautilus. Y, después de un fill así, todo el que envíe un reloj o "
        "responda a lo que él envió. Se "
        "arregla enviándolo desde el `on_bar` de velas externas: con una entrada a mercado, detrás "
        "de ella en la misma llamada; con una límite, en el de la vela de la estrategia o, antes, "
        "en el de las de 1m, suscribiéndose también a ellas. La prueba sigue contando en M.",
        IN_BAR,
    ),
    "unprotected": Note(
        "No position without the stop it was sent",
        "Ninguna posición acabó sin stop porque el suyo no se aceptara "
        "(`positions_without_their_stop` = 0). Un stop que se envía antes de que haya posición se "
        "rechaza; si la entrada se llena después y la posición se cierra antes del `on_bar` "
        "siguiente, en real iría sin protección y el run no lo diría. Se arregla enviándolo detrás "
        "de la entrada: en la misma llamada de `on_bar` si es a mercado o, si no, en `on_bar`, con "
        "la posición ya abierta. La prueba sigue contando en M.",
        TOLERANCE,
    ),
    "stopped": Note(
        "Not stopped by a problem",
        "La estrategia no se paró antes de acabar los datos por un problema: una orden rechazada "
        "o denegada (`order rejected`, `order denied`) o, en la SmaCross, un cierre que no dejó "
        "plana la posición (`close not filled`). El run queda `ok`, pero sus cifras son las de "
        "una estrategia que dejó de operar, y no se congela. Pararse por su propia regla (el stop "
        "de un grid que sale de su rango, `out of range`) no lo impide. Si el resultado es de "
        "antes de apuntar el motivo, hay que repetirlo." + SAME_TRIAL,
        FREEZE,
    ),
    "strategy": Note(
        "Current strategy code",
        "El código de la estrategia no ha cambiado desde el resultado. Si cambió (también un "
        "nombre), es otra prueba.",
        FAMILY,
    ),
    "sharpes": Note(
        "Two Sharpes",
        "Hacen falta al menos dos pruebas con Sharpe en la familia (Cayi, nov-2026): con una sola, "
        "la varianza entre pruebas es 0 y el DSR no baja nada.",
        DSR,
    ),
    "dsr": Note(
        "DSR at freeze",
        "El DSR de la prueba con la M de congelar (la de la familia más las pruebas en curso) "
        "tiene que llegar a 0.95, el listón para pasar a incubación (Cayi, nov-2026). La cifra "
        "se enseña truncada a tres decimales, no redondeada: un 0.9496 se lee 0.949, nunca "
        "0.950 sin llegar.",
        DSR,
    ),
    "in_progress": Note(
        "Trials in progress",
        "Lanzadas sin resultado todavía (o cuyo proceso murió) y combinaciones de un barrido aún "
        "sin lanzar. Al congelar, cada una cuenta como una prueba más: si no, congelar a mitad de "
        "barrido daría un listón más bajo del que habrá al acabar. Dejan de contar al dar "
        "resultado o, las sin lanzar, cuando su barrido acaba. Un lanzamiento sin resultado no "
        "dice si sigue en marcha o murió.",
        FAMILY,
    ),
    "family_warning": Note(
        "Family warning",
        "Algo que resta confianza al juicio de la familia sin impedir congelar: pocas pruebas "
        "(menos de 5, con las efectivas N^ al lado), pocos días, resultados de una prueba con "
        "datos o supuestos distintos, o una familia que arrancó con el código de otra. Y las "
        "pruebas cuyo resultado que cuenta es de otro simulador que el de ahora, o dejó límites "
        "atravesadas sin llenar (o es de antes de contarlas): `freeze` solo se lo exige a la "
        "prueba que congela, pero el listón sale de todas (Cayi, Reg-1, 2026-11-27: de momento, "
        "solo avisa).",
        FAMILY,
    ),
    "can": Note(
        "Can freeze",
        "Su mejor prueba pasa todas las comprobaciones de `freeze`. Congelar no se hace desde el "
        "panel: copia el comando y lánzalo en el worktree principal, en la rama `main` y con el "
        "árbol limpio (freeze hace un commit solo en local).",
        FREEZE,
    ),
    "wait": Note(
        "Wait",
        "Su mejor prueba pasaría con las pruebas que ya tienen resultado, pero no con las que "
        "están en curso: espera a que acaben (o a que su barrido termine) y vuelve a mirar.",
        FREEZE,
    ),
    "cannot": Note(
        "Cannot freeze",
        "Su mejor prueba no pasa alguna comprobación de `freeze` (✕): la lista dice cuál y qué "
        "hacer. No pasar el listón es lo normal, no una alarma. O la familia aún no tiene ninguna "
        "prueba con resultado, solo papeles (que nunca se congelan), pruebas en curso o que "
        "fallaron: no hay nada que congelar, ni lista que mirar.",
        FREEZE,
    ),
    "m": Note(
        "M (trials)",
        "Pruebas distintas de la familia con un resultado (ok o liquidada), más sus papeles, que "
        "cuentan desde que se lanzan, sin esperar a ningún resultado. Repetir una prueba no suma: "
        "vale su último resultado; lanzar otro papel, sí.",
        FAMILY,
    ),
    "m_at_freeze": Note(
        "M at freeze",
        "M más las pruebas en curso: la M con que `freeze` juzga. Es la del DSR grande.",
        FAMILY,
    ),
    "m_all": Note(
        "M, all BTC perp",
        "Pruebas distintas y papeles de todas las familias juntas. Va siempre al lado de la de la "
        "familia: abrir una familia nueva pone su contador a cero, y esto lo deja a la vista.",
        FAMILY,
    ),
    "sr0": Note(
        "SR0",
        "Sharpe anual que se espera de la mejor de M pruebas sin ninguna habilidad, dada la "
        "dispersión de los Sharpe de la familia. Crece con M: cuantas más pruebas, más alto el "
        "listón. Con la M de congelar.",
        DSR,
    ),
    "var": Note(
        "Sharpe variance",
        "Varianza de los Sharpe de las pruebas de la familia, anualizada. Rangos absurdos (un 40x "
        "que liquida al momento) la disparan y suben SR0 para todas.",
        DSR,
    ),
    "n_hat": Note(
        "N^ (effective)",
        "Pruebas independientes estimadas por su correlación media: probar 20 y 21 niveles es casi "
        "la misma prueba. Solo informa: el listón usa M (ante la duda, lo peor). 'n/c': el paper "
        "la da por mal condicionada (menos días comunes que M·(M−1)/2) o faltan rentabilidades.",
        "N efectivo",
    ),
    "curve": Note(
        "DSR as trials grow",
        "Cómo bajaría el DSR de la prueba elegida si la familia tuviera N pruebas, con la misma "
        "varianza entre ellas (N en escala log). Pasa mientras la curva está sobre 0.95: hasta la "
        "N de ruptura. Las rayas verticales, la M de hoy y la de congelar. Pulsa una fila de la "
        "tabla para ver la curva de otra prueba.",
        "N de ruptura",
    ),
    "sharpe": Note(
        "Sharpe",
        "Sharpe anualizado de las rentabilidades diarias de equity del rango entero, rellenando "
        "con 0 tras una liquidación, y con momentos poblacionales: puede diferir algo del `sharpe` "
        "del run.",
    ),
    "psr": Note(
        "PSR",
        "Probabilidad de que el Sharpe verdadero sea mayor que 0, vistos los días, la asimetría y "
        "la curtosis. No corrige por haber probado muchas: eso lo hace el DSR.",
        "PSR (Probabilistic Sharpe Ratio)",
    ),
    "dsr_at_freeze": Note(
        "DSR",
        "Probabilidad de que el Sharpe verdadero supere el que daría por suerte la mejor de M "
        "pruebas sin habilidad, con la M de congelar (la que decide). Listón: 0.95.",
        DSR,
    ),
    "dsr_results": Note(
        "DSR, results only",
        "El DSR con la M de las pruebas que ya tienen resultado, sin contar las que están en "
        "curso: el que pasará a valer si las en curso no llegan a dar resultado.",
        DSR,
    ),
    "break_n": Note(
        "Break N",
        "N de ruptura: el mayor número de pruebas con el que esta seguiría pasando 0.95, con la "
        "misma varianza. Si la familia llega a más, deja de pasar. '∞': ningún N la hunde.",
        "N de ruptura",
    ),
    "min_days": Note(
        "Min days",
        "Días de historia que harían falta, con los mismos momentos, para que su DSR llegara a "
        "0.95 (MinTRL). 'never': su Sharpe no supera SR0, ninguna muestra bastaría.",
        "MinTRL (longitud mínima del historial)",
    ),
    "days": Note(
        "Days",
        "Días de rentabilidades (T). Son días, no barras: una estrategia de 15m no gana más "
        "evidencia que una de 4h por tener más velas.",
    ),
    "skew": Note(
        "Skew",
        "Asimetría de las rentabilidades diarias. Un grid suele tenerla negativa (muchas ganancias "
        "pequeñas, pérdidas raras y grandes), y eso baja el PSR y el DSR.",
        "Asimetría y curtosis",
    ),
    "kurtosis": Note(
        "Kurt",
        "Curtosis cruda de las rentabilidades diarias: 3 en una normal. Más alta, colas más "
        "gordas, y menos confianza en el Sharpe.",
        "Asimetría y curtosis",
    ),
    "total_return": Note("Return", "Rentabilidad total del run sobre el capital inicial."),
    "run": Note(
        "Run",
        "El run de su último resultado. Pulsarlo lo abre en los gráficos; si su directorio ya no "
        "está en runs/ (se borró, o se lanzó en otro worktree), la prueba sigue contando.",
        "Run",
    ),
    "frozen": Note(
        "Frozen",
        "Configuraciones congeladas (`configs/frozen/`), con su DSR al congelar y el de hoy con la "
        "M de hoy. Si su familia sigue sumando pruebas, el de hoy baja: lo congelado no cambia y "
        "lo juzga la incubación, pero dice cuánto se sostendría hoy. Solo informa (Cayi, "
        "nov-2026). Una familia cuya mejor prueba ya está congelada, sin otra que se pueda "
        "congelar o que espere, sale ❄ Frozen as <nombre>, en gris: no es un fallo.",
        "Incubación",
    ),
    "attempts": Note(
        "Attempts",
        "Segundo intento (o tercero…): esta prueba ya se había congelado antes. Si dice no verdict "
        "(void), la incubación anterior acabó sin veredicto porque faltaban más minutos de los que "
        "admite su regla de huecos, y un fallo del servidor no dice nada de la estrategia (Cayi, "
        "Inc-10). El intento sin veredicto va sellado dentro de esta congelada con cómo iba: "
        "rentabilidad y drawdown de su ventana entera, medidos con huecos. No iba suspendiendo: un "
        "suspenso pesa más que los huecos y no deja congelar otra vez. Si dice never started, la "
        "anterior se congeló y no llegó a arrancar su incubación; van sellados su fecha y los días "
        "que pasaron hasta el intento siguiente, en los que el mercado ya se podía mirar.",
        "Incubación",
    ),
    "copy_freeze": Note(
        "Copy freeze command",
        "Copia al portapapeles el comando que congela esta prueba (no congela nada: el panel solo "
        "lee). Lánzalo en el worktree principal, en `main` y con el árbol limpio; cambia el "
        "nombre si quieres (minúsculas, dígitos, '.', '_' y '-'). La sella (DigiCert y Sectigo, "
        "solo con su huella) y hace un commit local; el push, aparte.",
        FREEZE,
    ),
}


def as_json() -> dict[str, dict]:
    """Devuelve el diccionario listo para JSON, con el formato de cada métrica ya resuelto."""
    return {key: asdict(m) | asdict(FORMATS[m.kind]) for key, m in METRICS.items()}


def notes_as_json() -> dict[str, dict]:
    """Devuelve los avisos, los valores con explicación, la procedencia y las pruebas, para JSON."""
    return {
        "warnings": {code: asdict(n) for code, n in (WARNINGS | PROVENANCE_WARNINGS).items()},
        "provenance": {key: asdict(n) for key, n in PROVENANCE.items()},
        "trials": {key: asdict(n) for key, n in TRIALS.items()},
        "values": {
            key: {code: asdict(n) for code, n in notes.items()}
            for key, notes in VALUE_NOTES.items()
        },
    }


# Unidades que van pegadas al número (5.90%, 1.40×); las demás, tras un espacio que no se parte.
ATTACHED_UNITS = ("%", "×")


def format_metric(value: object, key: str) -> str:
    """Formatea el valor de la métrica `key` como la interfaz: '+5.90%', '-8,950.91 USDC', 'yes'.

    Lo que falta, '—'. Un valor que redondeado es cero no lleva signo.
    """
    m = METRICS[key]
    f = FORMATS[m.kind]
    if value is None or (isinstance(value, float) and value != value):
        return "—"
    if m.kind == "bool":
        return "yes" if value else "no"
    if m.kind == "date":
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        when = when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)
        return f"{when:%Y-%m-%d %H:%M} UTC"
    if f.decimals is None or isinstance(value, bool) or not isinstance(value, int | float):
        return str(value)
    # Como Intl en el panel: redondeo hacia fuera del número decimal más corto que da el float
    # (0.00125 → 0.13%), no del binario exacto, que round() lleva a par (0.12%).
    x = Decimal(repr(value * f.scale)).quantize(Decimal(10) ** -f.decimals, ROUND_HALF_UP)
    x = abs(x) if x.is_zero() else x  # sin signo en el -0.00
    sign = "+" if m.signed and x > 0 else ""
    n = f"{sign}{x:,.{f.decimals}f}"
    if not f.unit:
        return n
    return f"{n}{f.unit}" if f.unit in ATTACHED_UNITS else f"{n}\u00a0{f.unit}"
