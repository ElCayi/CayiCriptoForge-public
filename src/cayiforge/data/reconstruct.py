"""Reconstruye los minutos que faltan del 1m de Hyperliquid con trades de CryptoHFTData (CHD).

    uv run --frozen python -P -m cayiforge.data.reconstruct --dry-run [--offline] ARCHIVO...
    uv run --frozen python -P -m cayiforge.data.reconstruct --apply ARCHIVO...
    uv run --frozen python -P -m cayiforge.data.reconstruct --revoke-reconstructed
    (--verbose con los dos primeros; en todos: [--catalog DIR] [--raw DIR]
    [--allow-symlinked-data])

Al 1m de Hyperliquid del catálogo le faltan minutos que salieron de la ventana de la API antes de
grabarse (docs/datos.md, "Hueco del 1m de Hyperliquid"). Con los trades de CHD, leídos como dato
no fiable (`chd`), se construyen velas de 1m, y esas velas solo valen para los minutos que
**faltan** en el catálogo (nunca cambian una vela que ya está). Cada tramo de 5m con algún minuto
reconstruido se agrega (los minutos del catálogo, tal como están; los que faltan, los de CHD) y
se compara con las dos 5m oficiales: la de la API (`candleSnapshot`, unos 17 días) y la del
catálogo, que es la oficial guardada.

`--dry-run` lo informa sin escribir nada. `--apply` escribe en el catálogo los minutos de los
tramos que cuadran exacto con las dos (`fillable`), guarda la evidencia y lo anota en `LOG`;
`--revoke-reconstructed` lo deshace.
"""

import argparse
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pandas as pd
from nautilus_trader.model.data import Bar
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data import hyperliquid, ledger
from cayiforge.data.bars import INTERVALS, Interval, bar_type, candles_to_bars
from cayiforge.data.catalog import check_precisions, locked, remove_bars, replace_series
from cayiforge.data.chd import (
    MAX_FILES,
    MINUTE,
    Trades,
    ambiguous_minutes,
    build_minutes,
    day_hour,
    load,
)
from cayiforge.data.crosscheck import SETTLE, aggregate, step_ms, summary
from cayiforge.data.ingest import refuse_symlinked
from cayiforge.data.quarantine import REVOKE_WORD, confirmed
from cayiforge.data.recorded import Candle, save, sha256

INSTRUMENT_ID = "BTC-USD-PERP.HYPERLIQUID"
SOURCE = "cryptohftdata"
SOURCE_URL = (
    "https://api.cryptohftdata.com/download?file="
    "hyperliquid_futures/<YYYY-MM-DD>/<HH>/BTC_trades.parquet"
)
TERMS_URL = "https://www.cryptohftdata.com/terms"
# En data/raw/hyperliquid, junto a los registros de `ledger`: solo se añade, una línea por
# `--apply` que escribe algo y una por `--revoke-reconstructed`.
LOG = "reconstructed.jsonl"
EVIDENCE = Path("reconstructed") / SOURCE
RULE = "exact open/high/low/close/volume/trades against both the API's 5m and the catalog's"
SPAN = step_ms("5m")  # el tramo con el que se valida: la API ya no da 1m de esas fechas


def catalog_candles(
    catalog: ParquetDataCatalog, instrument_id: str, interval: Interval
) -> dict[int, Candle]:
    """Lee las barras del catálogo como velas, por apertura en ms.

    El catálogo no guarda el número de operaciones: sus velas llevan 0.
    """
    identifier = str(bar_type(instrument_id, interval))
    step = step_ms(interval.name)
    bars: list[Bar] = catalog.bars(bar_types=[identifier])
    return {b.ts_event // 1_000_000 - step: bar_candle(b) for b in bars}


def bar_candle(bar: Bar) -> Candle:
    """Convierte una barra en vela, con 0 operaciones (las barras no las guardan)."""
    return Candle(
        str(bar.open.as_decimal()),
        str(bar.high.as_decimal()),
        str(bar.low.as_decimal()),
        str(bar.close.as_decimal()),
        str(bar.volume.as_decimal()),
        0,
    )


def api_candles(response: bytes, interval: Interval, now: pd.Timestamp) -> dict[int, dict]:
    """Las velas oficiales de una respuesta de `candleSnapshot` cerradas hace al menos `SETTLE`."""
    settled = int((now - SETTLE).timestamp() * 1000) - step_ms(interval.name)
    return {c["t"]: c for c in json.loads(response) if c["t"] <= settled}


FIELDS = ("open", "high", "low", "close", "volume", "trades")


@dataclass(frozen=True)
class Comparison:
    """Un tramo reconstruido frente a una vela oficial: qué campos difieren.

    `diffs` da, por campo, (reconstruido, oficial). Las operaciones solo se comparan si se
    saben de los dos lados: `trades_checked` es None si la oficial no las trae (las del
    catálogo), y False si las trae pero no se saben las del tramo.
    """

    against: str  # de dónde sale la oficial: "API" o "catalog"
    diffs: dict[str, tuple[Decimal | int, Decimal | int]]
    trades_checked: bool | None

    def __str__(self) -> str:
        if not self.diffs:
            unknown = " (trades unknown)" if self.trades_checked is False else ""
            return f"{self.against}: exact{unknown}"
        return f"{self.against}: " + ", ".join(
            f"{name} {mine} vs {theirs} ({mine - theirs:+})"
            for name, (mine, theirs) in self.diffs.items()
        )


def compare(against: str, mine: tuple, theirs: tuple) -> Comparison:
    """Compara dos velas resumidas como `crosscheck.aggregate`; operaciones None = no se saben."""
    checked = None if theirs[5] is None else mine[5] is not None
    diffs = {
        name: (a, b)
        for name, a, b in zip(FIELDS, mine, theirs, strict=True)
        if (name != "trades" or checked) and a != b
    }
    return Comparison(against, diffs, checked)


# Los campos en que un tramo con trades de menos nunca da más que la vela oficial, y en qué
# sentido: 1, no mayor; -1, no menor.
NEVER_MORE = {"high": 1, "low": -1, "volume": 1, "trades": 1}


def exceeds(comparison: Comparison) -> bool:
    """Dice si el tramo reconstruido da más que la vela oficial (`NEVER_MORE`).

    Que a CHD le falten trades explica un tramo con menos (01:15: volumen y operaciones de menos),
    o con otra apertura o cierre, pero no un máximo mayor, un mínimo menor, más volumen ni más
    operaciones: eso es que el archivo miente.
    """
    return any(
        name in NEVER_MORE and (mine - theirs) * NEVER_MORE[name] > 0
        for name, (mine, theirs) in comparison.diffs.items()
    )


def acceptable(comparison: Comparison) -> bool:
    """La regla para dar por bueno un tramo frente a una vela oficial: el único sitio que la dice.

    Exacto en todo, con las operaciones si se pueden mirar.
    """
    return not comparison.diffs


@dataclass
class Span:
    """Un tramo de 5m con algún minuto reconstruido, frente a sus velas oficiales."""

    start: int  # apertura, en ms
    from_catalog: int  # minutos que ya estaban en el catálogo
    from_trades: int  # minutos reconstruidos con CHD
    empty: int  # minutos sin vela en ninguno de los dos
    comparisons: list[Comparison]  # contra la API y contra el catálogo, las que haya
    missing: list[str]  # las fuentes oficiales sin vela para el tramo
    officials_differ: Comparison | None  # la 5m de la API frente a la del catálogo, si difieren


@dataclass
class Report:
    """Lo que sale de reconstruir y validar: lo que se informa y lo que `apply` escribe."""

    trades: Trades
    covered: list[int]  # los minutos con todos sus archivos, por apertura en ms
    candidates: dict[int, Candle]  # los minutos que faltan en el catálogo, construidos con CHD
    no_trades: list[int]  # minutos que faltan en el catálogo, cubiertos, pero sin trades en CHD
    uncovered: int  # minutos que faltan en el catálogo sin todos sus archivos de CHD
    gaps: list[list[int]]  # minutos que faltan en el catálogo dentro de su serie: [de, a]
    in_catalog: int  # minutos cubiertos que ya están en el catálogo
    differ: dict[int, tuple[Candle, Candle]]  # de esos, los distintos: (catálogo, CHD)
    # De esos, los que tienen volumen en el catálogo y ningún trade en CHD (también lo contradicen)
    absent: dict[int, Candle]
    edges: tuple[int, int]  # los no cubiertos que están en el catálogo: (cuántos, idénticos)
    # De esos, los que CHD da con más de lo que tiene el catálogo (`within`): (catálogo, CHD)
    beyond: dict[int, tuple[Candle, Candle]]
    # Los minutos de `ambiguous_minutes`: en el catálogo, de ellos idénticos, y candidatos.
    ambiguous: tuple[int, int, int]
    spans: list[Span]


def same(a: Candle, b: Candle) -> bool:
    """Dice si dos velas dan los mismos precios y volumen (las operaciones no se miran)."""
    return all(Decimal(x) == Decimal(y) for x, y in zip(a[:5], b[:5], strict=True))


def reconstruct(
    trades: Trades,
    catalog_1m: dict[int, Candle],
    catalog_5m: dict[int, Candle],
    api_5m: dict[int, dict] | None,
) -> Report:
    """Construye los minutos que faltan en el catálogo con CHD y valida cada tramo de 5m.

    Solo son candidatos los minutos cubiertos (`Trades.covered`) que faltan en `catalog_1m`
    entre su primera y su última vela: una vela que ya está nunca cambia. Cada tramo de 5m con
    algún candidato se agrega (los minutos del catálogo, tal como están; los candidatos, los de
    CHD) y se compara con la 5m de la API (`api_5m`, None sin red) y con la del catálogo; si esas
    dos difieren entre sí, se dice aparte. Las operaciones de un minuto del catálogo son las de
    CHD si su vela de CHD da lo mismo que la del catálogo; si no, las del tramo no se miran.
    """
    built = build_minutes(trades.trades)
    covered = [m for m in sorted(built) if trades.covered(m)]
    if covered:  # también los minutos sin ningún trade, entre el primero y el último
        covered = [m for m in range(covered[0], covered[-1] + MINUTE, MINUTE) if trades.covered(m)]
    first, last = (min(catalog_1m), max(catalog_1m)) if catalog_1m else (0, -1)
    missing = [m for m in covered if m not in catalog_1m and first < m < last]
    candidates = {m: built[m] for m in missing if m in built}
    present = [m for m in covered if m in catalog_1m and m in built]
    differ = {m: (catalog_1m[m], built[m]) for m in present if not same(catalog_1m[m], built[m])}
    absent = {
        m: catalog_1m[m]
        for m in covered
        if m in catalog_1m and m not in built and Decimal(catalog_1m[m].volume) != 0
    }
    covered_set = set(covered)
    edge = [m for m in built if m in catalog_1m and m not in covered_set]
    beyond = {m: (catalog_1m[m], built[m]) for m in edge if not within(built[m], catalog_1m[m])}
    ambiguous = ambiguous_minutes(trades.trades)
    gaps = ledger.ranges((m for m in range(first, last, MINUTE) if m not in catalog_1m), MINUTE)
    # Las operaciones que se saben de cada minuto: las de CHD, en los del catálogo solo si su vela
    # de CHD da la del catálogo.
    known_trades = {m: built[m].trades for m in present if m not in differ}
    known_trades |= {m: c.trades for m, c in candidates.items()}
    spans = [
        validate_span(start, catalog_1m, candidates, known_trades, catalog_5m, api_5m)
        for start in sorted({m // SPAN * SPAN for m in candidates})
    ]
    return Report(
        trades=trades,
        covered=covered,
        candidates=candidates,
        no_trades=[m for m in missing if m not in built],
        uncovered=sum(b - a + MINUTE for a, b in gaps) // MINUTE - len(missing),
        gaps=gaps,
        in_catalog=len(present) + len(absent),
        differ=differ,
        absent=absent,
        edges=(len(edge), sum(same(catalog_1m[m], built[m]) for m in edge)),
        beyond=beyond,
        ambiguous=(
            len(ambiguous & set(present)),
            len(ambiguous & (set(present) - set(differ))),
            len(ambiguous & set(candidates)),
        ),
        spans=spans,
    )


def within(chd: Candle, catalog: Candle) -> bool:
    """Dice si la vela de CHD de un minuto puede ser la del catálogo con trades de menos.

    Es lo único que explica que falte un archivo: máximo no mayor, mínimo no menor y volumen no
    mayor (apertura y cierre sí pueden ser otros; las operaciones, el catálogo no las guarda).
    """
    return (
        Decimal(chd.high) <= Decimal(catalog.high)
        and Decimal(chd.low) >= Decimal(catalog.low)
        and Decimal(chd.volume) <= Decimal(catalog.volume)
    )


def validate_span(
    start: int,
    catalog_1m: dict[int, Candle],
    candidates: dict[int, Candle],
    known_trades: dict[int, int],
    catalog_5m: dict[int, Candle],
    api_5m: dict[int, dict] | None,
) -> Span:
    """Agrega el tramo de 5m que abre en `start` y lo compara con sus 5m oficiales.

    Los minutos del catálogo van tal como están; los que faltan, los de `candidates`. Las
    operaciones del tramo solo se saben si se saben las de todos sus minutos (`known_trades`).
    """
    minutes = range(start, start + SPAN, MINUTE)
    members = [m for m in minutes if m in catalog_1m or m in candidates]
    candles = [catalog_1m[m] if m in catalog_1m else candidates[m] for m in members]
    counted = [known_trades[m] for m in members if m in known_trades]
    n = sum(counted) if len(counted) == len(members) else None
    mine = (*aggregate(candles, with_trades=False)[:5], n)
    official = {}
    if api_5m is not None and start in api_5m:
        official["API"] = summary(api_5m[start], with_trades=True)
    if start in catalog_5m:
        official["catalog"] = aggregate([catalog_5m[start]], with_trades=False)
    officials_differ = None
    if len(official) == 2:
        between = compare("API vs catalog", official["API"], official["catalog"])
        officials_differ = between if between.diffs else None
    sources = ("API", "catalog") if api_5m is not None else ("catalog",)
    return Span(
        start,
        sum(m in catalog_1m for m in minutes),
        sum(m in candidates for m in minutes),
        len(minutes) - len(members),
        [compare(name, mine, theirs) for name, theirs in official.items()],
        [name for name in sources if name not in official],
        officials_differ,
    )


def when(ms: int) -> str:
    """Escribe una hora en ms como AAAA-MM-DD HH:MM (UTC)."""
    return f"{pd.Timestamp(ms, unit='ms', tz='UTC'):%Y-%m-%d %H:%M}"


def show_candle(c: Candle) -> str:
    """Escribe una vela como O/H/L/C V."""
    return f"{c.open}/{c.high}/{c.low}/{c.close} V{c.volume}"


def report_lines(report: Report, verbose: bool = False) -> list[str]:
    """Escribe el informe de `reconstruct`, en líneas (lo dan `--dry-run` y `--apply`).

    :param verbose: todos los tramos de 5m, no solo los raros.
    """
    t = report.trades
    lines = [
        "CryptoHFTData trades (an unreliable source)",
        f"  files: {len(t.used)} used, {len(t.rejected)} rejected",
        *(f"    REJECTED {path}: {why}" for path, why in sorted(t.rejected.items())),
    ]
    if not t.trades:
        return [*lines, "  no usable trades"]
    lines += [
        f"  {len(t.trades):,} trades ({t.repeated} repeated across files, counted once), "
        f"trade_time {when(t.trades[0].time)} -> {when(t.trades[-1].time)}",
        f"  minutes with all their files: {len(report.covered):,}"
        + (f", {when(report.covered[0])} -> {when(report.covered[-1])}" if report.covered else ""),
        f"Catalog 1m ({INSTRUMENT_ID}), missing minutes inside its series:",
        *(f"  {when(a)} -> {when(b)} ({(b - a) // MINUTE + 1} min)" for a, b in report.gaps),
        f"Minutes already in the catalog: {report.in_catalog:,} covered by CHD, "
        f"{report.in_catalog - len(report.differ) - len(report.absent):,} identical, "
        f"{len(report.differ)} differ, "
        f"{len(report.absent)} absent from CHD "
        f"(and {report.edges[0]} more at the edges, not fully covered: {report.edges[1]} "
        f"identical, {len(report.beyond)} beyond the catalog's)",
        *(
            f"  DIFFERS {when(m)}: catalog {show_candle(a)}, CHD {show_candle(b)}"
            for m, (a, b) in sorted(report.differ.items())
        ),
        *(
            f"  ABSENT {when(m)}: catalog {show_candle(c)}, no CHD trades"
            for m, c in sorted(report.absent.items())
        ),
        *(
            f"  BEYOND {when(m)} (edge): catalog {show_candle(a)}, CHD {show_candle(b)}"
            for m, (a, b) in sorted(report.beyond.items())
        ),
        f"Candidates (missing from the catalog, built from CHD): {len(report.candidates):,}; "
        f"missing and covered but without CHD trades: {len(report.no_trades)}; missing "
        f"without all their CHD files: {report.uncovered:,}",
        *(f"  NO TRADES {when(m)}" for m in report.no_trades),
        "Minutes opening or closing on a millisecond with trades at several prices: "
        f"{report.ambiguous[0]} in the catalog ({report.ambiguous[1]} identical with the file's "
        f"order), {report.ambiguous[2]} among the candidates",
    ]
    good = [s for s in report.spans if fillable(s)]
    return [
        *lines,
        *span_lines(report.spans, verbose),
        f"Fillable ({RULE}): {len(good)} of {len(report.spans)} spans, "
        f"{len(to_fill(report)):,} minutes",
    ]


def span_lines(spans: list[Span], verbose: bool) -> list[str]:
    """Escribe el recuento de los tramos de 5m por fuente oficial y los raros, uno por línea."""
    by_source: dict[str, Counter[str]] = {}
    for span in spans:
        for c in span.comparisons:
            by_source.setdefault(c.against, Counter())["exact" if not c.diffs else "differ"] += 1
        for name in span.missing:
            by_source.setdefault(name, Counter())["no official candle"] += 1
    beyond = sum(any(exceeds(c) for c in s.comparisons) for s in spans)
    lines = [f"5m spans with candidates: {len(spans)} ({beyond} beyond the official)"]
    lines += [f"  against {name}: {dict(counts)}" for name, counts in by_source.items()]
    for span in spans:
        odd = (
            any(c.diffs or c.trades_checked is False for c in span.comparisons)
            or span.missing
            or span.officials_differ
        )
        if verbose or odd or span.empty:
            lines.append(
                f"  {when(span.start)} [{span.from_trades} from CHD, {span.from_catalog} from "
                f"the catalog, {span.empty} empty] "
                + "; ".join(str(c) for c in span.comparisons)
                + "".join(f"; {name}: no official candle" for name in span.missing)
            )
        if span.officials_differ:
            lines.append(
                f"  WARNING {when(span.start)} official 5m disagree: {span.officials_differ}"
            )
        if over := [c.against for c in span.comparisons if exceeds(c)]:
            lines.append(
                f"  BEYOND {when(span.start)} (5m): CHD has more than the {' and '.join(over)} "
                "candle"
            )
    return lines


def fillable(span: Span) -> bool:
    """Dice si los minutos reconstruidos de un tramo de 5m entran en el catálogo.

    Solo si cuadra (`acceptable`) con la 5m de la API, con sus operaciones, y con la del
    catálogo, y las dos están y coinciden entre sí. Si no, sus minutos se
    quedan como hueco.
    """
    against = {c.against: c for c in span.comparisons}
    return (
        set(against) == {"API", "catalog"}
        and against["API"].trades_checked is True
        and all(acceptable(c) for c in against.values())
        and span.officials_differ is None
    )


def to_fill(report: Report) -> dict[int, Candle]:
    """Los candidatos de `report` cuyo tramo de 5m entra en el catálogo (`fillable`)."""
    spans = {s.start: s for s in report.spans}
    return {m: c for m, c in report.candidates.items() if fillable(spans[m // SPAN * SPAN])}


def exact_bars(candles: dict[int, Candle], inst: Instrument) -> list[Bar]:
    """Convierte velas de 1m (por apertura en ms) en barras, que tienen que darlas exactas.

    :raises ValueError: si alguna no cabe en la precisión del instrumento.
    """
    opens = sorted(candles)
    bars = candles_to_bars(candles_frame(candles), inst, INTERVALS["1m"]) if opens else []
    for m, bar in zip(opens, bars, strict=True):
        if not same(bar_candle(bar), candles[m]):
            raise ValueError(
                f"the {when(m)} candle {show_candle(candles[m])} is not a {inst.id} bar"
            )
    return bars


def candles_frame(candles: dict[int, Candle]) -> pd.DataFrame:
    """Pone velas (por apertura en ms) en la tabla OHLCV que espera `candles_to_bars`."""
    opens = sorted(candles)
    return pd.DataFrame(
        [[float(x) for x in candles[m][:5]] for m in opens],
        columns=["open", "high", "low", "close", "volume"],
        index=pd.DatetimeIndex(pd.to_datetime(opens, unit="ms", utc=True)),
    )


def keep(data: bytes, target: Path) -> None:
    """Guarda `data` como evidencia en `target`, en solo lectura y sin sobrescribir.

    Si ya está y es idéntico, solo se asegura de que quede en solo lectura.

    :raises SystemExit: si ya hay otro contenido con ese nombre (lleva su sha256: no debería).
    """
    if not target.exists():
        save(data, target)
    elif sha256(target.read_bytes()) != sha256(data):
        raise SystemExit(f"{target} already exists with another content; nothing written")
    # También si ya estaba: un corte entre guardarla y el chmod la habría dejado escribible.
    target.chmod(0o444)


def apply(
    catalog: ParquetDataCatalog,
    archive: Path,
    trades: Trades,
    report: Report,
    response: bytes,
    now: pd.Timestamp,
) -> list[int]:
    """Escribe en el catálogo los minutos de `to_fill` que aún no están, con evidencia y registro.

    Antes de tocar el catálogo, copia a `archive/EVIDENCE` cada archivo de CHD usado y la
    respuesta `response` de la API de 5m (`keep`), y añade a `archive/LOG` una línea con todo:
    procedencia, archivos, referencias oficiales, minutos rellenados (con sus valores) y el
    resultado de cada tramo, también de los que no se rellenan. Una barra que ya está nunca
    cambia; si no hay nada que escribir, no guarda ni anota nada (repetirlo no hace nada).

    :param report: de `reconstruct` con el catálogo ya bloqueado (`locked`).
    :returns: las aperturas en ms de las barras escritas.
    :raises SystemExit: sin escribir nada, si la tanda de CHD no es de fiar (`distrust`).
    """
    if problems := distrust(trades, report):
        raise SystemExit(f"NOT APPLIED: {problems}; nothing written")
    found = catalog.instruments(instrument_ids=[INSTRUMENT_ID])
    if not found:
        raise SystemExit(f"{INSTRUMENT_ID} is not in the catalog; run the ingest first")
    inst = found[0]
    identifier = str(bar_type(inst, INTERVALS["1m"]))
    existing: list[Bar] = catalog.bars(bar_types=[identifier])
    stored = {b.ts_event for b in existing}
    bars = [b for b in exact_bars(to_fill(report), inst) if b.ts_event not in stored]
    if not bars:
        return []
    check_precisions(identifier, existing, bars)
    files, api_name = keep_evidence(archive / EVIDENCE, trades, response, now)
    opens = [b.ts_event // 1_000_000 - MINUTE for b in bars]
    filled = set(opens)
    # Primero se anota: un relleno sin anotar no se podría revocar.
    ledger.append(
        archive / LOG,
        {
            "at": f"{now:{ledger.TIME_FORMAT}}",
            "event": "filled",
            "bar_type": identifier,
            "source": SOURCE,
            "url": SOURCE_URL,
            "terms": TERMS_URL,
            "files": files,
            "official": {
                "api": [api_name, len(response), sha256(response)],
                "catalog": str(bar_type(inst, INTERVALS["5m"])),
            },
            "rule": RULE,
            "filled": ledger.ranges(opens, MINUTE),
            # Por minuto: apertura en ms, o, h, l, c, v y operaciones, tal como se escribe.
            "minutes": [[m, *report.candidates[m]] for m in opens],
            "spans": [span_record(s, filled) for s in report.spans],
        },
    )
    replace_series(catalog, sorted([*existing, *bars], key=lambda b: b.ts_event))
    return opens


def distrust(trades: Trades, report: Report) -> str | None:
    """Dice por qué no se escribe nada de esta tanda de CHD, o None si se puede.

    Si CHD da distinto un minuto que ya está en el catálogo (o no tiene ningún trade en uno con
    volumen; en los del borde, a los que les falta algún archivo, si da más de lo que tiene el
    catálogo: `within`), da en algún tramo más que la 5m oficial (`exceeds`), o algún archivo
    no pasa, esos archivos mienten o les faltan trades, y no se sabe si también en los tramos que
    cuadran: ante la duda, nada. Un tramo con menos que la oficial solo se queda
    como hueco.
    """
    problems = []
    if trades.rejected:
        problems.append(f"{len(trades.rejected)} CHD files rejected (REJECTED above)")
    if report.differ:
        problems.append(
            f"CHD differs from the catalog in {len(report.differ)} minutes (DIFFERS above)"
        )
    if report.absent:
        problems.append(
            f"CHD has no trades in {len(report.absent)} minutes the catalog has (ABSENT above)"
        )
    if report.beyond:
        problems.append(
            f"CHD has more than the catalog in {len(report.beyond)} edge minutes, which no "
            "missing file explains (BEYOND above)"
        )
    if spans := sum(any(exceeds(c) for c in s.comparisons) for s in report.spans):
        problems.append(
            f"CHD has more than the official 5m in {spans} spans, which no missing file "
            "explains (BEYOND above)"
        )
    return "; ".join(problems) or None


def would_apply(trades: Trades, report: Report, offline: bool) -> str:
    """Dice qué haría `--apply` con esta tanda: negarse y por qué, o cuántos minutos escribiría."""
    if problems := distrust(trades, report):
        return f"--apply would refuse: {problems}"
    if offline:
        return "--apply would not refuse; what it would write needs the API's 5m (not --offline)"
    return f"--apply would write {len(to_fill(report)):,} minutes"


def keep_evidence(
    folder: Path, trades: Trades, response: bytes, now: pd.Timestamp
) -> tuple[list[list], str]:
    """Guarda en `folder` (`keep`) los archivos de CHD usados y la respuesta de la API de 5m.

    Cada uno lleva su sha256 en el nombre.

    :returns: por archivo de CHD, [nombre guardado, nombre de entrada, bytes, sha256], y el
        nombre de la respuesta.
    """
    files = []
    for f in trades.used:
        name = f"{day_hour(f.hour)}-{f.sha256}.parquet"
        keep(f.data, folder / name)
        files.append([name, f.path.name, len(f.data), f.sha256])
    api_name = f"candleSnapshot-5m-{now:%Y%m%dT%H%M%SZ}-{sha256(response)}.json"
    keep(response, folder / api_name)
    return files, api_name


def span_record(span: Span, filled: set[int]) -> dict:
    """Resume un tramo para el registro: si se rellenó y qué dio frente a cada vela oficial."""
    return {
        "start": span.start,
        "filled": any(m in filled for m in range(span.start, span.start + SPAN, MINUTE)),
        "minutes": [span.from_trades, span.from_catalog, span.empty],  # de CHD, catálogo, vacíos
        "against": {c.against: comparison_record(c) for c in span.comparisons},
        "missing": span.missing,
        "officials_differ": comparison_record(span.officials_differ)
        if span.officials_differ
        else None,
    }


def comparison_record(c: Comparison) -> dict:
    """Resume una comparación: los campos que difieren (reconstruido, oficial), vacío si cuadra."""
    return {
        "diffs": {name: [str(a), str(b)] for name, (a, b) in c.diffs.items()},
        "trades_checked": c.trades_checked,
    }


def reconstructed(
    archive: Path, identifier: str, until: pd.Timestamp | None = None
) -> dict[int, list]:
    """Las barras de `identifier` que constan en `LOG` como reconstruidas y no revocadas.

    :param until: si se da, solo cuentan los sucesos anotados (`at`) hasta ese instante,
        incluido: lo que veía un run lanzado entonces. Sin él, lo de hoy.
    :returns: por apertura en ms, sus valores al escribirlas (o, h, l, c, v y operaciones).
    """
    found: dict[int, list] = {}
    for record in ledger.read(archive / LOG):
        if record.get("bar_type") != identifier:
            continue
        if until is not None and pd.Timestamp(record["at"]) > until:
            continue
        if record["event"] == "filled":
            found.update((m[0], m[1:]) for m in record["minutes"])
        elif record["event"] == "revoked":
            for m in ledger.expand(record["removed"] + record["gone"], MINUTE):
                found.pop(m, None)
    return found


def revoke(
    catalog: ParquetDataCatalog, archive: Path, now: pd.Timestamp, ask: Callable[[str], str] = input
) -> bool:
    """Quita del catálogo las barras reconstruidas que siguen como se escribieron, tras confirmarlo.

    Las que han cambiado desde entonces se quedan, y se avisa; las que ya no están se dan por
    revocadas. Lo anota en `LOG`, con una nota. Se puede repetir si se corta.

    :returns: si se revocó algo.
    """
    identifier = str(bar_type(INSTRUMENT_ID, INTERVALS["1m"]))
    written = reconstructed(archive, identifier)
    stored = catalog_candles(catalog, INSTRUMENT_ID, INTERVALS["1m"])
    gone = [m for m in sorted(written) if m not in stored]
    unchanged = [m for m in sorted(written) if m in stored and same(stored[m], Candle(*written[m]))]
    changed = [m for m in sorted(written) if m in stored and m not in unchanged]
    print(
        f"{len(written):,} reconstructed bars on record in {archive / LOG}: {len(unchanged):,} "
        f"unchanged in the catalog, {len(changed):,} changed since, {len(gone):,} not there"
    )
    if changed:
        print(
            "WARNING: these changed after being written and are left alone: "
            + ", ".join(f"{when(a)} -> {when(b)}" for a, b in ledger.ranges(changed, MINUTE))
        )
    if not unchanged and not gone:
        return False
    note = confirmed(ask, REVOKE_WORD, "remove the unchanged ones", "Why? ", "nothing revoked")
    if note is None:
        return False
    # Primero el catálogo: si se corta antes de anotarlo, la siguiente vez las da por quitadas
    # (`gone`); al revés, quedarían barras reconstruidas que el registro da por revocadas.
    if unchanged:
        remove_bars(catalog, identifier, {(m + MINUTE) * 1_000_000 for m in unchanged})
    ledger.append(
        archive / LOG,
        {
            "at": f"{now:{ledger.TIME_FORMAT}}",
            "event": "revoked",
            "bar_type": identifier,
            "removed": ledger.ranges(unchanged, MINUTE),
            "gone": ledger.ranges(gone, MINUTE),
            "changed": ledger.ranges(changed, MINUTE),
            "note": note,
        },
    )
    print(f"revoked: {len(unchanged):,} bars removed; recorded in {archive / LOG}")
    return True


def build(
    catalog: ParquetDataCatalog, files: list[Path], response: bytes | None, now: pd.Timestamp
) -> tuple[Trades, Report]:
    """Lee los archivos de CHD y el catálogo y hace `reconstruct` (con la API, si hay respuesta)."""
    trades = load(files)
    return trades, reconstruct(
        trades,
        catalog_candles(catalog, INSTRUMENT_ID, INTERVALS["1m"]),
        catalog_candles(catalog, INSTRUMENT_ID, INTERVALS["5m"]),
        None if response is None else api_candles(response, INTERVALS["5m"], now),
    )


def main() -> None:
    """Punto de entrada: informa, rellena o revoca (el uso, en el docstring del módulo)."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("files", nargs="*", type=Path, help="archivos de trades de CHD")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry-run", action="store_true", help="leer, construir, validar e informar sin escribir"
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="escribir en el catálogo los minutos de los tramos que cuadran exacto",
    )
    mode.add_argument(
        "--revoke-reconstructed",
        action="store_true",
        help="quitar del catálogo lo reconstruido que siga como se escribió (pide confirmación)",
    )
    parser.add_argument("--catalog", type=Path, default=Path("data/catalog"))
    parser.add_argument(
        "--raw",
        type=Path,
        default=Path("data/raw"),
        help="evidencia y registro, en <raw>/hyperliquid",
    )
    parser.add_argument(
        "--offline", action="store_true", help="con --dry-run: sin la API, solo la 5m del catálogo"
    )
    parser.add_argument(
        "--verbose", action="store_true", help="todos los tramos, no solo los raros"
    )
    parser.add_argument(
        "--allow-symlinked-data",
        action="store_true",
        help="escribir aunque --catalog o --raw pasen por un symlink (el data/ de un worktree)",
    )
    args = parser.parse_args()
    if args.revoke_reconstructed == bool(args.files):
        parser.error("CHD files go with --dry-run and --apply, and only with them")
    if args.offline and not args.dry_run:
        parser.error("--offline is only for --dry-run: --apply needs the API's 5m")
    if len(args.files) > MAX_FILES:
        parser.error(f"at most {MAX_FILES} CHD files per run (a long gap goes in several runs)")
    # Absoluta: ParquetDataCatalog es un singleton por argumentos (ingest.main lo explica).
    catalog = ParquetDataCatalog(str(args.catalog.absolute()))
    if args.dry_run:
        now = pd.Timestamp.now(tz="UTC")
        response = None if args.offline else hyperliquid.candle_snapshot(INTERVALS["5m"], now)
        trades, report = build(catalog, args.files, response, now)
        print("\n".join(report_lines(report, args.verbose)))
        print(would_apply(trades, report, offline=response is None))
        print("DRY RUN: nothing written")
        return
    if not args.allow_symlinked_data:
        refuse_symlinked((args.catalog, args.raw), "this")
    archive = args.raw / "hyperliquid"
    with locked(catalog):
        now = pd.Timestamp.now(tz="UTC")
        if args.revoke_reconstructed:
            revoke(catalog, archive, now)
            return
        response = hyperliquid.candle_snapshot(INTERVALS["5m"], now)
        trades, report = build(catalog, args.files, response, now)
        # flush: si apply se niega, su "above" va a stderr y tiene que salir tras el informe.
        print("\n".join(report_lines(report, args.verbose)), flush=True)
        opens = apply(catalog, archive, trades, report, response, now)
    if opens:
        print(
            f"FILLED {len(opens):,} bars: "
            + ", ".join(f"{when(a)} -> {when(b)}" for a, b in ledger.ranges(opens, MINUTE))
            + f"; evidence in {archive / EVIDENCE}, recorded in {archive / LOG}"
        )
    else:  # lo que ya está en el catálogo no es candidato: repetirlo también acaba aquí
        print("nothing to fill: no missing minute is in a span that passes the check")


if __name__ == "__main__":
    main()
