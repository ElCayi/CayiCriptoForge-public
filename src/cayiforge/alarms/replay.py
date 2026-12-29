"""Repetir alarmas sobre velas cerradas: dónde habrían sonado.

`replay(alarmas, velas)` es la misma función que usará el vivo tras cada vela cerrada (Al-1):
pasa las velas por un `BacktestEngine` de Nautilus con las alarmas como actores y devuelve todos
los avisos. No pasa por `runner.run` ni escribe nada: una alarma no gana ni pierde dinero (Al-x).
Lo que apunta cada repetición del Lab es `lab.record_replay`, fuera del motor; la del vivo no
apunta nada.

Nautilus no deja añadir velas sin su instrumento, ni un instrumento sin un venue. Por eso el motor
lleva un venue simulado mínimo, con saldo simbólico: es solo el andamio que pide, sin nada de
Hyperliquid (ni su módulo, ni funding, ni margen), y nadie envía órdenes.

El proceso que repite alarmas se niega a arrancar si ve algo que parece una clave, o cualquier
credencial de systemd (`refuse_keys`): el cliente de datos de Nautilus 1.231 coge la de
Hyperliquid del entorno sin avisar.
"""

import itertools
import os
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

import pandas as pd
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import BTC, USD
from nautilus_trader.model.data import Bar
from nautilus_trader.model.enums import AccountType, OmsType
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.alarms import config
from cayiforge.alarms.alert import Alert
from cayiforge.alarms.base import Alarm
from cayiforge.alarms.config import AlarmSpec, alarm_class
from cayiforge.data.bars import INTERVALS, Interval, bar_type, gaps

# Las claves que el adaptador de Hyperliquid de Nautilus 1.231 lee del entorno.
KEY_VARIABLES = (
    "HYPERLIQUID_PK",
    "HYPERLIQUID_TESTNET_PK",
    "HYPERLIQUID_VAULT",
    "HYPERLIQUID_TESTNET_VAULT",
)
# Lo que delata una clave en una variable con HYPERLIQUID en el nombre, en cualquier sitio:
# HYPERLIQUID_PRIVATEKEY, HYPERLIQUID_API_SECRETS o HYPERLIQUIDPK.
KEY_PARTS = ("PK", "KEY", "SECRET", "VAULT")
# Con la palabra HL, solo palabras enteras (entre "_"): HL_INITIAL_WORKSPACE_TOKEN no es una clave.
HL_KEY_WORDS = frozenset({*KEY_PARTS, "PRIVATEKEY", "SECRETKEY"})
# Lo que, al final del nombre de cualquier variable y como palabra entera, delata una clave. Sin
# SEED suelta: RANDOM_SEED o NUMPY_SEED son semillas de números al azar, no de una wallet.
KEY_ENDINGS = ("PRIVATE_KEY", "PRIVATEKEY", "MNEMONIC", "SEED_PHRASE")
# Las credenciales de systemd ($CREDENTIALS_DIRECTORY) que este proceso admite: ninguna. El token
# de Telegram será del repartidor, que es otro proceso.
ALLOWED_CREDENTIALS: frozenset[str] = frozenset()


def key_variable(name: str) -> bool:
    """Dice si el nombre de una variable de entorno parece el de una clave (nunca mira su valor).

    Las de `KEY_VARIABLES`; las que llevan `HYPERLIQUID` y una de `KEY_PARTS` en cualquier
    sitio; las que llevan la palabra `HL` y otra de `HL_KEY_WORDS`; y las que acaban en una de
    `KEY_ENDINGS` como palabra entera (`WALLET_SEED_PHRASE` sí, `RANDOM_SEED` no).
    """
    upper = name.upper()
    words = upper.split("_")
    hyperliquid = "HYPERLIQUID" in upper and any(part in upper for part in KEY_PARTS)
    hl = "HL" in words and not HL_KEY_WORDS.isdisjoint(words)
    ending = any(upper == end or upper.endswith("_" + end) for end in KEY_ENDINGS)
    return name in KEY_VARIABLES or hyperliquid or hl or ending


def refuse_keys(environ: Mapping[str, str] | None = None) -> None:
    """Se niega a seguir si este proceso tiene a mano algo que parece una clave.

    Es una red, no la garantía (que será la unidad de systemd sin credenciales, docs/alarmas.md).
    Mira los nombres de las variables (`key_variable`) y, si existe `$CREDENTIALS_DIRECTORY`,
    cualquier credencial que no esté en `ALLOWED_CREDENTIALS`. Nunca lee ni enseña un valor.

    :raises RuntimeError: si encuentra alguna.
    """
    env = os.environ if environ is None else environ
    found = sorted(name for name in env if key_variable(name))
    credentials = env.get("CREDENTIALS_DIRECTORY")
    if credentials and Path(credentials).is_dir():
        found += [
            f"$CREDENTIALS_DIRECTORY/{p.name}"
            for p in sorted(Path(credentials).iterdir())
            if p.name not in ALLOWED_CREDENTIALS
        ]
    if found:
        raise RuntimeError(
            f"refusing to replay alarms with keys or credentials in reach ({', '.join(found)}): "
            "an alarm process must have none"
        )


def replay(alarms: Sequence[AlarmSpec], bars: Sequence[Bar]) -> list[Alert]:
    """Repite las `alarms` sobre `bars` y devuelve todos los avisos, por orden de vela.

    Todas las alarmas, del mismo instrumento e intervalo, van en un solo motor; en la misma vela,
    los avisos salen en el orden de `alarms` y, dentro de cada una, en el de sus reglas.

    :param bars: velas cerradas de ese instrumento e intervalo, fechadas al cierre como en el
        catálogo (`bars.candles_to_bars`: `ts_event` = `ts_init`), cada una después de la
        anterior. Una vela repetida (tramos pedidos a la API que se solapan) cambiaría lo que
        mira cada regla, no solo duplicaría el aviso.
    :raises RuntimeError: si el proceso tiene una clave a mano (`refuse_keys`), o si el código
        de las alarmas o del motor cambió en disco desde que este proceso lo cargó.
    :raises ValueError: si no hay alarmas, se repite un nombre, no comparten instrumento e
        intervalo, las velas son de otro, o no van en orden estricto o no están fechadas al
        cierre.
    """
    refuse_keys()
    if not alarms:
        raise ValueError("no alarms to replay")
    if len({a.name for a in alarms}) != len(alarms):
        raise ValueError("two alarms with the same name")
    if len({(a.instrument, a.bar) for a in alarms}) != 1:
        raise ValueError("alarms replayed together must share instrument and bar")
    btype = bar_type(alarms[0].instrument, INTERVALS[alarms[0].bar])
    if any(b.bar_type != btype for b in bars):
        raise ValueError(f"every bar must be a {btype} bar")
    if any(b.ts_event != b.ts_init for b in bars):
        raise ValueError("every bar must have ts_event == ts_init (dated at its close)")
    if any(b.ts_event <= a.ts_event for a, b in itertools.pairwise(bars)):
        raise ValueError("bars must go strictly forward in time: one is repeated or out of order")
    if not bars:
        return []
    out: list[Alert] = []
    engine_hash = config.loaded_engine_sha256()
    actors: list[Alarm] = [alarm_class(a.path)(a, out.append, engine_hash) for a in alarms]
    engine = scaffold(bars[0])
    try:  # el motor reserva recursos nativos: se liberan también si algo falla
        engine.add_data(list(bars))
        for actor in actors:
            engine.add_actor(actor)
        engine.run()
    finally:
        engine.dispose()
    if changed := config.code_changed(alarms):
        raise RuntimeError(
            f"code changed during the run: {', '.join(changed)}; its alerts would be signed "
            "with hashes of code that did not compute them: run it again in a new process"
        )
    return sorted(out, key=lambda a: a.bar_close)  # estable: respeta el orden dentro de la vela


def scaffold(bar: Bar) -> BacktestEngine:
    """Crea el motor con el venue y el instrumento mínimos que Nautilus exige para las velas.

    Un perpetuo genérico con el id del instrumento de las velas y sus precisiones, en una cuenta
    de margen con 1 USD. Nada de Hyperliquid: ni módulo, ni funding, ni comisiones.
    """
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True), run_analysis=False)
    )
    iid = bar.bar_type.instrument_id
    engine.add_venue(
        venue=iid.venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=USD,
        starting_balances=[Money(1, USD)],
    )
    price_precision, size_precision = bar.close.precision, bar.volume.precision
    engine.add_instrument(
        CryptoPerpetual(
            instrument_id=iid,
            raw_symbol=iid.symbol,
            base_currency=BTC,
            quote_currency=USD,
            settlement_currency=USD,
            is_inverse=False,
            price_precision=price_precision,
            size_precision=size_precision,
            price_increment=Price(Decimal(1).scaleb(-price_precision), price_precision),
            size_increment=Quantity(Decimal(1).scaleb(-size_precision), size_precision),
            ts_event=0,
            ts_init=0,
        )
    )
    return engine


def utc(s: str) -> pd.Timestamp:
    """Pasa una fecha ISO a Timestamp en UTC; sin zona, se toma como UTC (como el runner)."""
    t = pd.Timestamp(s)
    return t.tz_localize("UTC") if t.tz is None else t.tz_convert("UTC")


class Gap(NamedTuple):
    """Un hueco del catálogo: faltan `missing` velas justo antes de la que cierra en `before`."""

    missing: int
    before: pd.Timestamp


class Replayed(NamedTuple):
    """Lo que da `replay_catalog`: los avisos, las velas del tramo, las mal calentadas y huecos.

    Y las horas de cierre, en ns, de lo leído (para su huella, `lab.data_read_sha256`) y del
    tramo; None sin velas.
    """

    alerts: list[Alert]
    bars: int  # las velas del tramo, sin las del calentamiento
    unwarmed: int  # las primeras del tramo sin calentamiento completo (el catálogo empieza tarde)
    gaps: list[Gap]  # los huecos del catálogo en el tramo o en su calentamiento
    read: tuple[int, int] | None = None  # la primera y la última vela leídas, con calentamiento
    closes: tuple[int, int] | None = None  # la primera y la última vela del tramo


def catalog_gaps(bars: Sequence[Bar], interval: Interval) -> list[Gap]:
    """Dice dónde faltan velas entre `bars` (`data.bars.gaps`) y cuántas."""
    closes = pd.DatetimeIndex(pd.to_datetime([b.ts_event for b in bars], unit="ns", utc=True))
    found = gaps(closes, interval)
    after = pd.DatetimeIndex(found.index)  # la vela que sigue a cada hueco
    return [Gap(round(d / interval.delta) - 1, t) for t, d in zip(after, found, strict=True)]


def catalog_bars(
    catalog: ParquetDataCatalog, spec: AlarmSpec, start: pd.Timestamp, end: pd.Timestamp
) -> list[Bar]:
    """Lee del catálogo las velas de `spec` que cierran en [start, end).

    Como `runner.strategy_bars`: el catálogo marca cada vela con su cierre.
    """
    btype = str(bar_type(spec.instrument, INTERVALS[spec.bar]))
    bars = catalog.bars(bar_types=[btype], start=start.value, end=end.value)
    return [b for b in bars if start.value <= b.ts_init < end.value]


def lead_bars(
    catalog: ParquetDataCatalog, spec: AlarmSpec, start: pd.Timestamp, lead: int
) -> list[Bar]:
    """Lee las `lead` velas de `spec` que cierran justo antes de `start`, o las que haya.

    Por velas y no por tiempo, como el vivo: tras un hueco, busca más atrás. Amplía la ventana por
    tramos (×4 cada vez) hasta tenerlas o pasar del principio del catálogo, sin leerlo entero.
    """
    btype = str(bar_type(spec.instrument, INTERVALS[spec.bar]))
    first = catalog.query_first_timestamp(Bar, btype)
    if not lead or first is None:
        return []
    span = lead * INTERVALS[spec.bar].delta.value
    while True:
        # En ns y no restando un Timedelta: Timestamp - Timedelta aquí hace que basedpyright
        # infiera mal `chart.bar_open` (depende del orden en que mira los archivos).
        since = max(start.value - span, first.value)
        found = catalog_bars(catalog, spec, pd.Timestamp(since, tz="UTC"), start)
        if len(found) >= lead or since <= first.value:
            return found[-lead:]
        span *= 4


def replay_catalog(
    alarms: Sequence[AlarmSpec],
    start: pd.Timestamp,
    end: pd.Timestamp,
    catalog: str | Path = "data/catalog",
) -> Replayed:
    """Repite las `alarms` sobre las velas del catálogo que cierran en [start, end).

    Calienta con las velas de antes de `start`: tantas como el `lead` más largo (`lead_bars`),
    así la primera vela del tramo suena como con toda la historia, también tras un hueco. Solo
    devuelve los avisos de velas que cierran desde `start`. Si el catálogo empieza antes de
    tenerlas todas, las primeras velas del tramo pueden no sonar como sonarían con más historia:
    `unwarmed` dice cuántas. Las velas se cuentan como las contará el vivo, pero el vivo las pide
    a la API, que no tiene los huecos del grabador: `gaps` dice dónde falta alguna, en el tramo o
    en su calentamiento, porque lo que suene justo después no es lo que el vivo habría visto.

    :raises ValueError: si no hay alarmas (y lo de `replay`).
    """
    if not alarms:
        raise ValueError("no alarms to replay")
    lead = max(a.lead for a in alarms)
    data = ParquetDataCatalog(str(catalog))
    before = lead_bars(data, alarms[0], start, lead)
    bars = catalog_bars(data, alarms[0], start, end)
    start_ms = start.value // 1_000_000
    alerts = [a for a in replay(alarms, before + bars) if a.bar_close >= start_ms]
    read = before + bars
    holes = catalog_gaps(read, INTERVALS[alarms[0].bar])
    return Replayed(
        alerts,
        len(bars),
        min(len(bars), lead - len(before)),
        holes,
        (read[0].ts_init, read[-1].ts_init) if read else None,
        (bars[0].ts_init, bars[-1].ts_init) if bars else None,
    )


config.loaded_engine_sha256()  # el motor que este proceso acaba de importar
