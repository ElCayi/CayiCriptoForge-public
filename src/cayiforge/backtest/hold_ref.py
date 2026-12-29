"""La referencia de hold de un run: un largo 1x del mismo perp, calculado al leer el run.

Compra en la primera barra del run toda la equity inicial (redondeada al lote, como la estrategia
Hold), pagando la comisión taker y el deslizamiento de la entrada, y la mantiene en 1x hasta el
final del rango: cada pago de funding de su calendario (el de Hyperliquid o el proxy,
con su factor) se paga vendiendo un poco de BTC, y lo cobrado compra un poco más, en vez de
acumularse como una deuda en USDC. Así nunca baja de cero ni se liquida, y paga todo su funding.
Esos reajustes van sin comisión ni deslizamiento, a propósito (Hd-7a): la vara queda un pelo más
alta, nunca más baja. Por lo mismo compra más que la estrategia Hold, que desde la regla de margen
(ronda 19, M19-3) calcula su tamaño al cierre con el colchón de envío y compra un 0,5 % menos.

Calcula también la curva de tamaño fijo, la de un run de Hold que comprara lo mismo mientras no se
liquida, que no vende nada y paga el funding del margen (Hd-1a). Sin liquidación: en un run largo
el funding la lleva bajo cero, donde el run de Hold ya se habría liquidado (en `d4e2`, hacia
2022-01). No se enseña, pero es la que un test compara al céntimo con un run de Hold que no se
liquida, el guardián de lo que se copia del simulador (abajo).

Como el run solo guarda el funding de cuando tenía posición y los precios a los cierres de sus
barras, lo que necesita lo lee del catálogo al abrir el run, como el gráfico (Hd-2a): las barras
de la estrategia y las de ejecución, y el calendario de funding. Si la huella de esos datos ya no
es la que leyó el run (`data_read_sha256`), lo dice (`hold_check`).

Fuera del hash del simulador. Usa sus funciones (barras, calendario de funding, instrumento,
huella, redondeo al lote) importándolas; el coste del deslizamiento y el pago de funding son una
línea dentro de `HyperliquidModule` y van copiados aquí (Hd-1a). El guardián es un test que
compara al céntimo la curva de tamaño fijo con la de un run de la estrategia Hold que no se
liquida y compra lo mismo: con `exposure` un 0,5 % por encima de 1 y un apalancamiento que le deje
sitio (tests/test_hold_ref.py).
"""

import dataclasses
import functools
import json
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.parquet as pq
from nautilus_trader.model.currencies import USDC
from nautilus_trader.model.data import BarType
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import FIXED_SCALAR, Money, Price
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.backtest import config, runner
from cayiforge.backtest.exchange_rules import floor_qty
from cayiforge.backtest.venue import sim_instrument
from cayiforge.data.bars import INTERVALS, bar_type

NOT_AVAILABLE = "not available"
# La columna de la curva del hold; en el gráfico del panel se pide aparte, porque no está en
# equity.parquet.
COLUMN = "hold_equity"
# La curva de tamaño fijo, la de un run de Hold mientras no se liquida: solo para el guardián,
# no se enseña.
FIXED_COLUMN = "fixed_size_equity"
# El cierre con que se valora cada barra; de él sale `price_return`.
MARK_COLUMN = "mark"
# Lo que añade a la ficha del run (metric_help.METRICS).
METRICS = ("hold_return", "price_return", "excess_vs_hold", "hold_check")
# Los valores de `hold_check` que no son "ok": cortos, que la ficha no los parte; su explicación
# está en metric_help.HOLD_CHECKS.
DATA_CHANGED = "data changed"  # la huella de lo leído ya no es la del run
DATA_UNKNOWN = "unknown data"  # el run no guarda la huella


@dataclasses.dataclass(frozen=True)
class HoldReference:
    """La referencia de hold de un run.

    `curve`: lo de `hold_curve`, al cierre de cada barra de la estrategia, del primero al final
    del rango. `entry_price`: el cierre al que compra. `check`: "ok", o qué hay que saber de los
    datos con que se calculó.
    """

    curve: pd.DataFrame
    capital: float
    entry_price: float
    check: str

    @property
    def hold_return(self) -> float:
        """Rentabilidad del hold en 1x al final del rango, sobre la equity inicial."""
        return float(self.curve[COLUMN].iloc[-1]) / self.capital - 1

    @property
    def fixed_size_return(self) -> float:
        """Rentabilidad del hold de tamaño fijo (un run de Hold sin liquidar) al final del rango."""
        return float(self.curve[FIXED_COLUMN].iloc[-1]) / self.capital - 1

    @property
    def price_return(self) -> float:
        """Cuánto cambió el precio del perp (≈ BTC al contado) de la compra al final del rango."""
        return float(self.curve[MARK_COLUMN].iloc[-1]) / self.entry_price - 1


def shown(run_dir: Path, root: Path) -> tuple[HoldReference | None, dict[str, object]]:
    """Calcula la referencia de un run guardado para la ficha, sin que un fallo la tumbe.

    :param root: contra el que se resuelve la ruta relativa del catálogo de la config (como el
        panel con las velas).
    :returns: la referencia y lo que añade a la ficha (METRICS); si no se puede calcular, (None,
        las cifras como "not available" y `hold_check` con el motivo).
    """
    try:
        hold = reference(run_dir, root)
    # Lo que no se previó también va a la ficha con su motivo, no a un 500 que la tumbe.
    except Exception as exc:
        reason = f"{NOT_AVAILABLE}: {type(exc).__name__}: {exc}"
        return None, {"hold_return": NOT_AVAILABLE, "price_return": NOT_AVAILABLE,
                      "excess_vs_hold": NOT_AVAILABLE, "hold_check": reason}  # fmt: skip
    run_return = json.loads((run_dir / "metrics.json").read_text()).get("total_return")
    excess = run_return - hold.hold_return if isinstance(run_return, int | float) else None
    return hold, {
        "hold_return": hold.hold_return,
        "price_return": hold.price_return,
        "excess_vs_hold": excess,
        "hold_check": hold.check,
    }


def reference(run_dir: Path, root: Path) -> HoldReference:
    """Calcula la referencia de hold de un run guardado (ver el módulo).

    Se guarda la última calculada de cada run (`cached`), porque la ficha y el gráfico la piden
    por separado. El run no cambia, pero el catálogo sí (la ingesta escribe con el panel abierto):
    la clave lleva el nombre, el tamaño y la fecha de cada archivo de datos que lee, y una vela
    reescrita da otra.

    :raises ValueError: si el catálogo ya no tiene el instrumento, las barras o el funding del run.
    """
    cfg = run_config(run_dir, root)
    catalog = ParquetDataCatalog(cfg.data.catalog)
    btype = bar_type(cfg.data.instrument, INTERVALS[cfg.data.bar])
    exec_type = bar_type(cfg.data.instrument, INTERVALS[cfg.data.execution_bar])
    files = runner.data_files(catalog, cfg, btype, exec_type)
    stamp = tuple((str(f), f.stat().st_size, f.stat().st_mtime_ns) for f in files)
    return cached(run_dir.resolve(), root.resolve(), stamp)


@functools.lru_cache(maxsize=32)
def cached(run_dir: Path, root: Path, stamp: tuple) -> HoldReference:
    """Calcula `reference` una vez por run, raíz y estado de sus archivos de datos (`stamp`)."""
    cfg = run_config(run_dir, root)
    catalog = ParquetDataCatalog(cfg.data.catalog)
    found = catalog.instruments(instrument_ids=[cfg.data.instrument])
    if not found:
        raise ValueError(f"the catalog at {cfg.data.catalog} has no {cfg.data.instrument}")
    (data_instrument,) = found
    instrument = sim_instrument(data_instrument, cfg)
    btype = bar_type(instrument, INTERVALS[cfg.data.bar])
    exec_type = bar_type(instrument, INTERVALS[cfg.data.execution_bar])
    start, end = runner.timestamp(cfg.data.start), runner.timestamp(cfg.data.end)
    bars = closes(catalog, btype, start.value if start else None, end.value if end else None)
    if not len(bars):
        raise ValueError(f"the catalog at {cfg.data.catalog} has no {btype} bars in the run")
    first, last = int(bars.index[0]), int(bars.index[-1])
    # Las de ejecución, como runner.execution_bars: de la primera barra de la estrategia a la
    # última, ambas incluidas.
    exec_closes = bars if exec_type == btype else closes(catalog, exec_type, first, last + 1)
    if exec_type != btype:
        check_coverage(bars, exec_closes, btype, exec_type, cfg.data.max_unwatched_share)
    funding = runner.funding_schedule(catalog, cfg, first, last)
    curve, entry_price = hold_curve(cfg, instrument, bars, exec_closes, funding)

    read = json.loads((run_dir / "run.json").read_text()).get("data_read_sha256")
    if read is None:
        check = DATA_CHANGED if not same_instants(curve, run_dir) else DATA_UNKNOWN
    elif read != runner.data_read_sha256(
        catalog, cfg, {btype, exec_type}, data_instrument, first, last
    ):
        check = DATA_CHANGED
    else:
        check = "ok"
    return HoldReference(
        curve=curve, capital=cfg.account.capital, entry_price=entry_price, check=check
    )


PRICE_BYTES = 16  # el entero de precisión fija del catálogo (precisión alta de Nautilus)


def closes(
    catalog: ParquetDataCatalog, btype: BarType, first: int | None, end: int | None
) -> pd.Series:
    """Lee del catálogo los cierres de las barras de `btype` con `ts_init` en [first, end).

    Con pyarrow, solo `ts_init` y `close`, sin construir una `Bar` de Nautilus por barra: un run de
    años en 1m son millones. Los precios van en el entero de precisión fija de Nautilus (16 bytes,
    little endian, por `FIXED_SCALAR`), redondeados a su precisión como hace `chart.py`.

    :returns: los cierres, indexados por `ts_init` (ns), en orden y sin repetidos.
    :raises ValueError: si el precio no ocupa 16 bytes (la precisión estándar de Nautilus, de 8,
        se leería mal en silencio).
    """
    files = sorted((Path(catalog.path) / "data" / "bar" / str(btype)).glob("*.parquet"))
    if not files:
        return pd.Series(dtype=float)
    where = None
    if first is not None:
        where = pc.field("ts_init") >= first
    if end is not None:
        upto = pc.field("ts_init") < end
        where = upto if where is None else where & upto
    table = ds.dataset(files, format="parquet").to_table(columns=["ts_init", "close"], filter=where)
    kind = table.schema.field("close").type
    if not (isinstance(kind, pa.FixedSizeBinaryType) and kind.byte_width == PRICE_BYTES):
        raise ValueError(
            f"the catalog stores the {btype} prices as {kind}, not as the {PRICE_BYTES}-byte "
            "fixed point this reads: the hold would come out with wrong prices"
        )
    raw = table["close"].combine_chunks()
    words = np.frombuffer(raw.buffers()[1], dtype="<u8")  # pyright: ignore[reportArgumentType] (un búfer de Arrow)
    words = words[raw.offset * 2 : (raw.offset + len(raw)) * 2].reshape(-1, 2)
    value = words[:, 1].view(np.int64).astype(float) * 2.0**64 + words[:, 0].astype(float)
    precision = int(pq.read_schema(files[0]).metadata[b"price_precision"])
    series = pd.Series(
        np.round(value / FIXED_SCALAR, precision),
        index=table["ts_init"].to_numpy().astype(np.int64),
    ).sort_index()
    return series[~series.index.duplicated()]


def check_coverage(
    bars: pd.Series,
    exec_closes: pd.Series,
    btype: BarType,
    exec_type: BarType,
    max_unwatched: float,
) -> None:
    """Falla, como `runner.execution_bars`, si al catálogo le faltan barras de ejecución.

    Si alguna barra de la estrategia (salvo la primera) no tiene ninguna dentro, o faltan más de
    `max_unwatched` de ellas, hoy el run no se podría repetir: el hold no se calcula con unos datos
    que no son los que el run leyó. La misma cuenta que el runner (`runner.coverage`).

    :raises ValueError: en esos dos casos.
    """
    c = runner.coverage(
        bars.index.to_numpy(np.int64),
        exec_closes.index.to_numpy(np.int64),
        pd.Timedelta(btype.spec.timedelta).value,
        pd.Timedelta(exec_type.spec.timedelta).value,
    )
    if c.without:
        raise ValueError(
            f"{c.without} {btype} bars without {exec_type} execution bars inside: "
            "the catalog no longer has what the run read"
        )
    if c.missing > max_unwatched * c.expected:
        raise ValueError(
            f"{c.missing:.0f} of {c.expected} {exec_type} bars missing, more than the "
            f"{max_unwatched:.1%} allowed: the catalog no longer has what the run read"
        )


def same_instants(curve: pd.DataFrame, run_dir: Path) -> bool:
    """Dice si el hold tiene los mismos instantes que la curva del run, hasta donde llega ella.

    Sin la fila de la liquidación, que no cae en el cierre de una barra. Si no coinciden, el
    catálogo ya no es el que leyó el run (velas añadidas o quitadas dentro de su tramo).
    """
    run = pd.read_parquet(run_dir / "equity.parquet").ts
    if json.loads((run_dir / "run.json").read_text()).get("liquidation"):
        run = run.iloc[:-1]
    run_ns = run.dt.as_unit("ns").astype("int64").to_numpy()
    hold_ns = curve.ts.dt.as_unit("ns").astype("int64").to_numpy()
    if len(run_ns):
        hold_ns = hold_ns[hold_ns <= run_ns[-1]]
    return np.array_equal(hold_ns, run_ns)


def run_config(run_dir: Path, root: Path) -> config.RunConfig:
    """Lee la config del run como la repetiría `run`, con el catálogo resuelto contra `root`."""
    family = json.loads((run_dir / "config.json").read_text()).get("family")
    with warnings.catch_warnings():  # las configs antiguas avisan de lo que completan
        warnings.simplefilter("ignore")
        cfg = config.load(run_dir / "config.json", None if family else "unknown")
    return dataclasses.replace(cfg, data=dataclasses.replace(
        cfg.data, catalog=str(root / cfg.data.catalog)
    ))  # fmt: skip


def hold_curve(
    cfg: config.RunConfig,
    instrument: CryptoPerpetual,
    bars: pd.Series,
    exec_closes: pd.Series,
    funding: list[runner.FundingPayment],
) -> tuple[pd.DataFrame, float]:
    """Calcula la equity del hold, en 1x y de tamaño fijo, al cierre de cada barra de la estrategia.

    Los dos compran en la primera barra, a mercado, `floor_qty(capital / cierre)` al cierre, y
    pagan la comisión taker y el deslizamiento: un 0,5 % más que un run de Hold con `exposure` = 1,
    que calcula su tamaño con el colchón de envío (M19-3; la vara no baja, Hd-7a). Desde
    entonces, cada pago de funding (`funding_due`):

    - **de tamaño fijo** (`fixed_size_equity`, el run de Hold mientras no se liquida): se paga del
      margen, en USDC, y el tamaño no cambia; sin liquidación, aunque el funding la lleve bajo cero;
    - **en 1x** (`hold_equity`, Hd-5d): se paga vendiendo BTC al mismo cierre con que se calcula
      (lo cobrado compra), sin comisión ni deslizamiento (Hd-7a). Un pago con tasa `r` cuesta
      `btc × cierre × r` y vende ese importe a ese cierre, así que el tamaño queda en
      `btc × (1 − r)` y lo que la cuenta tiene fuera de la posición no cambia: el nocional sigue
      a la misma distancia de la equity que tras la compra (lo que costó entrar).

    Valora la posición, como `process`, con el último cierre de ejecución hasta el de la barra: si
    falta su minuto, el de antes; y una barra sin ninguno antes (falta el de la primera) no tiene
    fila, como en el run. El de 1x no baja de cero: si llegara (una tasa del 100 % o un precio casi
    nulo, que nunca se han visto), se queda en cero hasta el final.

    :param bars: y `exec_closes`, los cierres por `ts_init` (`closes`); las de ejecución empiezan
        en la primera de la estrategia, y si son las mismas, son ellas.
    :param instrument: el de `venue.sim_instrument`, con el lote y las comisiones de Hyperliquid.
    :returns: la curva, con `ts`, `hold_equity`, `fixed_size_equity` y `mark` (el cierre con que
        se valora), y el cierre al que compra.
    """
    capital = cfg.account.capital
    entry_px = float(bars.iloc[0])
    entry = Price(entry_px, instrument.price_precision)
    qty = floor_qty(instrument, capital / entry_px)
    btc = qty.as_double()
    # La comisión como MakerTakerFeeModel de Nautilus (el que usa el motor): nocional por la tasa,
    # en Decimal, y a Money.
    notional = instrument.notional_value(qty, entry).as_decimal()
    fee = Money(notional * instrument.taker_fee, USDC).as_double()
    # Copiado de HyperliquidModule.charge_slippage (venue.py): el deslizamiento de una orden a
    # mercado, cargado a la cuenta como un coste.
    slippage = Money(btc * entry_px * cfg.venue.slippage_bps / 10_000, USDC).as_double()
    balance = capital - fee - slippage

    ts = bars.index.to_numpy(np.int64)
    exec_ts = exec_closes.index.to_numpy(np.int64)
    seen = np.searchsorted(exec_ts, ts, side="right") - 1  # el último cierre de ejecución ≤ ts
    valued = seen >= 0
    marks = exec_closes.to_numpy()[seen[valued]]
    due, rate, close = funding_due(funding, exec_ts, exec_closes.to_numpy())
    # Copiado de HyperliquidModule.pay_funding (venue.py): una tasa positiva hace pagar a los
    # largos; cada pago, redondeado como Money.
    paid = np.array(
        [Money(-btc * c * r, USDC).as_double() for c, r in zip(close, rate, strict=True)]
    )
    upto = np.searchsorted(due, ts[valued], "right")  # cuántos pagos han vencido en cada barra
    paid_at = np.concatenate([[0.0], np.cumsum(paid)])[upto]
    fixed = balance + paid_at + btc * (marks - entry_px)

    # La fracción del tamaño de la compra que queda tras los pagos vencidos en cada barra.
    size_left = np.concatenate([[1.0], np.cumprod(np.clip(1 - rate, 0, None))])[upto]
    at_1x = balance - btc * entry_px + btc * size_left * marks
    ruined = np.maximum.accumulate(at_1x <= 0)
    curve = pd.DataFrame({
        "ts": pd.to_datetime(ts[valued], utc=True),
        COLUMN: np.where(ruined, 0.0, at_1x),
        FIXED_COLUMN: fixed,
        MARK_COLUMN: marks,
    })  # fmt: skip
    return curve, entry_px


def funding_due(
    funding: list[runner.FundingPayment],
    exec_ts: np.ndarray,
    exec_close: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Calcula cuándo vence cada pago de funding del hold, con qué tasa y con qué cierre se paga.

    Cada pago vence en la primera barra de ejecución de su instante o posterior y se paga con el
    cierre de la barra de ejecución anterior, como `HyperliquidModule.pay_funding`. Los que vencen
    en la primera de ejecución (sin cierre anterior) o después de la última no se pagan. Como las de
    ejecución empiezan en la barra de la compra, o después si le falta su minuto (`hold_curve`),
    eso deja fuera los que vencen hasta ella: el hold compra a su cierre, tras ellos.

    :param exec_ts: y `exec_close`, los instantes (ns, en orden) y los cierres de ejecución.
    :returns: el instante de la barra en que vence cada pago, en orden; su tasa (positiva si pagan
        los largos) y el cierre con que se paga.
    """
    if not funding:
        return np.array([], dtype=np.int64), np.array([]), np.array([])
    at = np.array([f[0] for f in funding], dtype=np.int64)
    rate = np.array([f[1] for f in funding])
    due = np.searchsorted(exec_ts, at, side="left")  # la primera barra con ts_init ≥ el pago
    valid = (due > 0) & (due < len(exec_ts))
    due, rate = due[valid], rate[valid]
    return exec_ts[due], rate, exec_close[due - 1]
