"""Calcula la banda de referencia de una congelada: con qué se compara su incubación.

La congelada, sin tocarla, relanzada desde muchas fechas de inicio: una ventana cada
`reference.every_days` días desde la primera barra de su catálogo, cada una de `reference.days`
días, con su instrumento, su catálogo y su simulador (el bloque `incubation.reference`, sellado
con ella; docs/backtest.md, "Incubación"). En el backtest de siempre, no en el modo de
incubación. Aquí solo se calculan y se apuntan las cifras de cada ventana; los percentiles y el
veredicto son del juez.

No son pruebas: no pasan por el registro de pruebas (`runner.run`), así que no
mueven la M ni la V de ninguna familia. Van a su propia cadena, `incubation.jsonl`, junto al
registro: una línea por banda, escrita solo cuando está completa, y una sola banda por congelada.
El camino de cada día de cada ventana (`daily`, §3 del run 41) va aparte, en `band-days/`, con
su sha256 en la línea (`write_days`).
Lo hecho hasta un corte se guarda en un borrador y se reanuda solo si todo lo que fija el
resultado sigue igual, también la huella del catálogo; si no, de cero.

La banda empieza en la primera ventana que se puede simular: las
que no se pueden preparar por falta de datos, seguidas al principio, se apuntan con su motivo y
no entran en ella. Cualquier otro fallo, y uno después de la primera simulada, niega la banda.

Fuera del hash del simulador (simulator.SIMULATOR): no mueve el resultado de ningún backtest.
"""

import dataclasses
import fcntl
import hashlib
import json
import math
import os
import re
import subprocess
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import pyarrow.dataset as ds

from cayiforge.backtest import chain, config, metrics, runner, store, timestamp, trials
from cayiforge.backtest.config import RunConfig
from cayiforge.data.bars import INTERVALS, bar_type

# La cadena y los borradores: sus nombres y su lectura, en chain.py, que el panel carga sin el
# runner (Inc-10).
LOG = chain.LOG  # en el directorio del registro (`trials.location`)
DRAFTS = chain.DRAFTS  # los borradores, uno por congelada
BAND_DAYS = chain.BAND_DAYS  # el camino de cada día de cada banda, uno por congelada (§3)
DAYS = "days"  # en una ventana del borrador: su camino día a día (`daily`)
# Del camino de cada día: la banda guarda los dos primeros; la incubación, los tres (§3).
TOTAL_RETURN, MAX_DRAWDOWN, DRAWDOWN = "total_return", "max_drawdown", "drawdown"
BAND_PATHS = (TOTAL_RETURN, MAX_DRAWDOWN)
PENDING = ".new"  # una serie del catálogo a medio reescribir (data/catalog.py)
DAY_NS = 86_400_000_000_000
ERROR = "error"  # en una ventana de `skipped`: por qué no se pudo simular
SHA256 = re.compile(r"[0-9a-f]{64}")
# La cabecera de una banda: lo que la fija antes de calcularla (`plan`), en este orden.
HEADER_KEYS = (
    "frozen_id",
    "frozen_sha256",
    "strategy_sha256",
    "simulator_sha256",
    "band_sha256",
    "reference",
    "catalog_start",
    "catalog_end",
    "windows",
    "data",
)


class Refused(ValueError):
    """La banda se niega: no se puede calcular, o la apuntada no es la de esta congelada.

    `code`, el de la negativa que apunta `incubate` (`chain.REFUSALS`), si no es `band_failed`.
    """

    def __init__(self, reason: str, code: str | None = None) -> None:
        """La negativa, con su motivo y, si lo tiene, su `code`."""
        super().__init__(reason)
        self.code = code


class MissingData(Exception):
    """A una ventana le faltan datos al prepararla: la única que se descarta al principio.

    No es un `ValueError`, para que ningún otro fallo pase por ella.
    """


@dataclass(frozen=True)
class Window:
    """Una ventana de la banda: barras de la estrategia con cierre en `[start, end)`."""

    start: pd.Timestamp
    end: pd.Timestamp

    def to_dict(self) -> dict[str, str]:
        """La ventana como texto ISO, como va en el registro."""
        return {"start": self.start.isoformat(), "end": self.end.isoformat()}


def windows(first: pd.Timestamp, end: pd.Timestamp, every_days: int, days: int) -> list[Window]:
    """Lista las ventanas que caben enteras en el catálogo.

    La k-ésima empieza en `first + k · every_days` y acaba `days` días después (excluido). Cabe
    si acaba en `end` o antes: su última barra está en el catálogo. La primera que no cabe y las
    siguientes, fuera.

    :param first: el cierre de la primera barra de la estrategia en el catálogo.
    :param end: el cierre de la última más un intervalo, el `end` exclusivo del catálogo.
    :raises Refused: si `every_days` o `days` no son enteros positivos.
    """
    if not all(
        isinstance(n, int) and not isinstance(n, bool) and n >= 1 for n in (every_days, days)
    ):
        raise Refused(
            f"every_days = {every_days!r}, days = {days!r}: whole numbers of days, at least one"
        )
    step, span = every_days * DAY_NS, days * DAY_NS
    fits = (end.value - first.value - span) // step + 1  # con enteros: en ns, sin redondeos
    starts = [first.value + k * step for k in range(max(fits, 0))]
    return [Window(pd.Timestamp(s, tz="UTC"), pd.Timestamp(s + span, tz="UTC")) for s in starts]


def catalog_span(catalog: Path, instrument: str, bar: str) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Devuelve el cierre de la primera barra `bar` de `instrument` en el catálogo y su `end`.

    El `end`, exclusivo: el cierre de la última más un intervalo, el que fija el runner a lo que
    usa (`prepare`).

    :raises Refused: si el catálogo no tiene ninguna.
    """
    btype = str(bar_type(instrument, INTERVALS[bar]))
    files = sorted((catalog / "data" / "bar" / btype).glob("*.parquet"))
    if not files:
        raise Refused(f"no {btype} bars in {catalog}: nothing to make the band with")
    # Por tandas y solo esa columna: `to_table` carga en memoria el archivo entero (`pre_buffer`), y
    # una pasada del papel lo pagaría en cada llamada. Las opciones, las de `paper.series_digests`.
    batches = ds.dataset(files, format="parquet").to_batches(
        columns=["ts_init"],
        batch_readahead=0,
        fragment_readahead=1,
        fragment_scan_options=ds.ParquetFragmentScanOptions(pre_buffer=False),
        use_threads=False,
    )
    closes = [b.column("ts_init").to_numpy().astype("int64") for b in batches if b.num_rows]
    first = min(int(c.min()) for c in closes)
    end = max(int(c.max()) for c in closes) + INTERVALS[bar].delta.value
    return pd.Timestamp(first, tz="UTC"), pd.Timestamp(end, tz="UTC")


def series_dirs(catalog: Path, cfg: RunConfig) -> list[Path]:
    """Lista los directorios de las series que lee una ventana, como `runner.data_files`.

    Barras de la estrategia y de ejecución, el instrumento, el funding de Hyperliquid y el proxy.
    """
    root = catalog / "data"
    types = {
        bar_type(cfg.data.instrument, INTERVALS[b]) for b in (cfg.data.bar, cfg.data.execution_bar)
    }
    proxy = cfg.venue.funding_proxy_instrument
    return sorted(
        {
            *(root / "bar" / str(t) for t in types),
            root / "crypto_perpetual" / cfg.data.instrument,
            root / "funding_rate_update" / cfg.venue.funding_instrument,
            *([root / "funding_rate_update" / proxy] if proxy else []),
        }
    )


def catalog_print(catalog: Path, dirs: list[Path]) -> list[dict]:
    """Calcula la huella de lo que leen las ventanas: cada archivo de `dirs`, con cualquier nombre.

    Ruta relativa al catálogo, tamaño y sha256. Una ingesta o un `--pull` reescriben cada serie
    en un solo archivo cuyo nombre lleva su primera y su última marca (data/catalog.py), así que
    una serie que crece cambia de nombre y de bytes; uno a medio escribir deja un `.new`, que
    también se ve.

    :raises Refused: si un archivo desaparece mientras la toma (el catálogo cambió).
    """
    out = []
    for d in dirs:
        for f in sorted(p for p in d.glob("*") if p.is_file()) if d.is_dir() else []:
            h = hashlib.sha256()
            try:
                with open(f, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                    size = os.fstat(fh.fileno()).st_size
            except FileNotFoundError as exc:  # renombrado entre listarlo y abrirlo: un `--pull`
                raise Refused(changed(catalog)) from exc
            out.append(
                {"path": f.relative_to(catalog).as_posix(), "bytes": size, "sha256": h.hexdigest()}
            )
    return out


@dataclass(frozen=True)
class Plan:
    """Lo que fija una banda antes de calcularla: su cabecera, y con qué se simula cada ventana."""

    frozen: dict
    asked: RunConfig  # su config pedida, con el instrumento y el catálogo de `reference`
    catalog: Path
    dirs: list[Path]  # los directorios de las series que leen las ventanas (`series_dirs`)
    planned: list[Window]
    header: dict  # la del borrador, y la que `incubate` apunta antes de calcularla (Inc-8)


def plan(frozen_path: Path, repo: Path = store.REPO, root: Path | None = None) -> Plan:
    """Comprueba que se puede calcular la banda de la congelada `frozen_path` y fija su cabecera.

    Se niega si `frozen_path` no es una congelada que escribió `freeze` (su evento en el registro
    de pruebas, `frozen_by`), si ya tiene banda, si el simulador de este proceso o el del disco no
    es el de su resultado (`reference.simulator_sha256`), si el código de su estrategia no es el
    congelado, o si el catálogo tiene una escritura a medias. Los sellos y git, no: son de
    `timestamp.require`, que `incubate` llama antes.

    La cabecera (`HEADER_KEYS`): la congelada, su estrategia y su simulador, el código de este
    módulo, el bloque `reference`, el rango del catálogo, la lista de ventanas y la huella del
    catálogo. Con ella fija, la banda ya está determinada (la simulación es determinista), así
    que `incubate` la apunta antes de calcularla y mide sobre ella el plazo de Inc-8 (revisor del
    paso 4, M-1).

    :param repo: donde se resuelve `reference.catalog` (relativo al repo).
    :param root: el directorio del registro de pruebas, donde está su evento `freeze` y donde va
        `incubation.jsonl`; por defecto, `trials.location()`.
    :raises Refused: si se niega, con el motivo.
    """
    root = root or trials.location()
    raw, frozen = read_frozen(frozen_path)
    frozen_id, ref = frozen["id"], frozen["incubation"]["reference"]
    if ref.get("from") != "catalog_start":
        raise Refused(f"{frozen_id}: its band starts from {ref.get('from')!r}, not catalog_start")
    frozen_by(frozen_path, frozen_id, raw, root)
    if bands_of(frozen_id, root):
        raise Refused(f"{frozen_id} already has its band in {root / LOG}: a frozen has only one")
    path = frozen["config"]["strategy"]["path"]
    same_code(frozen_id, ref["simulator_sha256"], path, frozen["strategy_sha256"])
    catalog = repo / ref["catalog"]
    asked = reference_config(frozen, catalog)
    # La huella antes que el rango: un `--pull` entre los dos cambia la huella, que se vuelve a
    # mirar al acabar; al revés, el rango y las ventanas serían de otro catálogo que la huella.
    dirs = series_dirs(catalog, asked)
    seen = catalog_print(catalog, dirs)
    pending = [f["path"] for f in seen if f["path"].endswith(PENDING)]
    if pending:
        raise Refused(
            f"a write to the catalog is unfinished ({', '.join(pending)}): let the "
            "next ingest finish it, then compute the band",
            "catalog_unfinished",
        )
    first, end = catalog_span(catalog, ref["instrument"], asked.data.bar)
    planned = windows(first, end, ref["every_days"], ref["days"])
    if not planned:
        raise Refused(f"{frozen_id}: no window of {ref['days']} days fits in {catalog}")
    header = {
        "frozen_id": frozen_id,
        "frozen_sha256": hashlib.sha256(raw).hexdigest(),
        "strategy_sha256": frozen["strategy_sha256"],
        "simulator_sha256": ref["simulator_sha256"],
        "band_sha256": trials.code_sha256(Path(__file__)),
        "reference": ref,
        "catalog_start": first.isoformat(),
        "catalog_end": end.isoformat(),
        "windows": [w.to_dict() for w in planned],
        "data": seen,
    }
    return Plan(frozen, asked, catalog, dirs, planned, header)


@contextmanager
def reading(catalog: Path) -> Iterator[None]:
    """Reserva el catálogo para leerlo: su candado (`data/catalog.py`), compartido y sin esperar.

    Mientras lo tiene, una ingesta o una reconstrucción que empiece se niega ella (su candado es
    exclusivo); si ya hay una, se niega este.

    :raises Refused: si una ingesta o una reconstrucción lo tienen.
    """
    if not catalog.is_dir():  # nada que proteger: lo de después dice que no está
        yield
        return
    with open(catalog / ".lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused(
                f"an ingest or a reconstruct is writing {catalog}: run it again when it ends",
                "catalog_busy",
            ) from None
        yield


def compute(
    frozen_path: Path,
    repo: Path = store.REPO,
    root: Path | None = None,
    *,
    pledged: dict,
) -> dict:
    """Calcula la banda de la congelada `frozen_path` y la apunta en `incubation.jsonl`.

    Se niega antes de empezar en los casos de `plan`, y si su cabecera no es la de `pledged`.
    Cada ventana, con `runner.prepare` y `runner.simulate`, que no apuntan nada en el registro de
    pruebas. Al acabar, vuelve a mirar el código, la congelada y la huella del catálogo: si algo
    cambió, se niega sin apuntar nada. Si no, escribe el camino diario de sus ventanas en su
    temporal (`write_days`), después la línea, con su sha256 (`days_sha256`), y por último le da
    su nombre (`settle_days`).

    Todo con el catálogo reservado para leer (`reading`, revisor del corrector del paso 4, m-9):
    un `--pull` que llegue mientras se niega él, en vez de tirar el borrador y, pasado el plazo de
    Inc-8, dejar a la congelada sin banda.

    Las ventanas a las que les faltan datos al prepararlas (`MissingData`), seguidas al
    principio, se apuntan aparte (`skipped`, con su motivo) y no entran en la banda.
    Una que falla después de la primera simulada la niega entera, igual que si
    no se simula ninguna. Cualquier otro fallo (memoria, disco, la simulación) la niega sin
    apuntar la ventana en el borrador: el siguiente intento la repite.

    :param repo: donde se resuelve `reference.catalog` (relativo al repo).
    :param root: el directorio del registro de pruebas, donde está su evento `freeze` y donde va
        `incubation.jsonl`; por defecto, `trials.location()`.
    :param pledged: la cabecera que se apuntó antes de calcularla (el evento de `incubate`).
        Obligatoria: una banda sin cabecera apuntada antes, `incubate` la niega siempre (revisor
        del corrector del paso 4, m-7).
    :returns: la línea apuntada.
    :raises Refused: si se niega, con el motivo.
    """
    root = root or trials.location()
    _, frozen = read_frozen(frozen_path)
    with reading(repo / frozen["incubation"]["reference"]["catalog"]):
        return computing(frozen_path, repo, root, pledged)


def computing(frozen_path: Path, repo: Path, root: Path, pledged: dict) -> dict:
    """`compute`, ya con el catálogo reservado para leer (`reading`)."""
    planned_band = plan(frozen_path, repo, root)
    frozen, asked = planned_band.frozen, planned_band.asked
    catalog, dirs, planned = planned_band.catalog, planned_band.dirs, planned_band.planned
    header, seen = planned_band.header, planned_band.header["data"]
    frozen_id, path = header["frozen_id"], frozen["config"]["strategy"]["path"]
    if differ := unlike(header, pledged):
        raise Refused(
            f"the band of {frozen_id} would not be the one pledged at {pledged.get('at')} "
            f"({', '.join(differ)} differ): nothing computed"
        )
    draft = root / DRAFTS / f"{frozen_id}.jsonl"
    with drafting(draft):
        done = resumed(draft, header)
        for k in range(len(done), len(planned)):
            w = planned[k]
            try:
                row = measure(window_config(asked, w), f"band-{frozen_id}-{k}")
            except Exception as exc:
                if catalog_print(catalog, dirs) != seen:
                    draft.unlink()
                    raise Refused(changed(catalog)) from exc
                if not isinstance(exc, MissingData):
                    raise Refused(
                        f"window {k} ({w.start} -> {w.end}) failed: {type(exc).__name__}: {exc}. "
                        "Only a window that lacks data to be prepared is skipped (Cayi, Inc-6 = "
                        "b), so there is no band yet: nothing recorded for it, and trying again "
                        "repeats it"
                    ) from exc
                if any(ERROR not in r for r in done):
                    raise Refused(
                        f"window {k} ({w.start} -> {w.end}) cannot be simulated: {exc}. The band "
                        "started before it, so there is no band (Cayi, Inc-6 = b)"
                    ) from exc
                row = {ERROR: str(exc)}  # aún al principio: fuera
            keep(draft, {"k": k, **row})
            done.append(row)
        if all(ERROR in r for r in done):
            raise Refused(f"{frozen_id}: no window can be simulated, so there is no band")
        if catalog_print(catalog, dirs) != seen:
            draft.unlink()
            raise Refused(changed(catalog))
        if hashlib.sha256(frozen_path.read_bytes()).hexdigest() != header["frozen_sha256"]:
            raise Refused(f"{frozen_path} changed during the band: nothing recorded")
        code = trials.code_changed(path, frozen["strategy_sha256"])
        if code:
            raise Refused(f"the {code} changed during the band: nothing recorded")
        if bands_of(frozen_id, root):
            raise Refused(f"{frozen_id} got a band while this one ran: nothing recorded")
        rows: list[dict] = [w.to_dict() | row for w, row in zip(planned, done, strict=True)]
        skipped = [r for r in rows if ERROR in r]  # las primeras, seguidas: el bucle lo asegura
        simulated = rows[len(skipped) :]
        paths = [r.pop(DAYS, None) for r in simulated]
        days = frozen["incubation"]["reference"]["days"]
        # Antes que la línea, que lleva su sha256: así la cubre el ancla de la línea (§3). Con
        # su nombre, después: un camino sin su línea nunca entra en una foto (revisor de la
        # tanda A, M-1).
        days_sha256 = write_days(root, frozen_id, days, simulated, paths)
        event = {
            "event": chain.BAND,
            **header,
            "skipped": skipped,
            "windows": simulated,
            "days_sha256": days_sha256,
        }
        line = append(event, root)
        settle_days(root, frozen_id, days_sha256)
        draft.unlink()
    return line


def reference_config(frozen: dict, catalog: Path) -> RunConfig:
    """La config de las ventanas de la banda: la pedida de la congelada, con su `reference`.

    El instrumento de `reference` y su catálogo, `catalog` (ya resuelto en el repo); las fechas,
    las de cada ventana (`window_config`).
    """
    asked = config.from_dict(frozen["config"])
    instrument = frozen["incubation"]["reference"]["instrument"]
    data = dataclasses.replace(asked.data, instrument=instrument, catalog=str(catalog))
    return dataclasses.replace(asked, data=data)


def window_config(asked: RunConfig, window: Window) -> RunConfig:
    """La config de una ventana: `asked` (`reference_config`) con sus fechas."""
    data = dataclasses.replace(
        asked.data, start=window.start.isoformat(), end=window.end.isoformat()
    )
    return dataclasses.replace(asked, data=data)


def unlike(header: dict, pledged: dict) -> list[str]:
    """Dice qué campos de la cabecera `header` no son los de `pledged` (una apuntada, o leída).

    Los de `header`, con sus valores como los deja el JSON.
    """
    wanted = json.loads(json.dumps(header))
    return [k for k, v in wanted.items() if pledged.get(k) != v]


def header_of(event: dict) -> dict:
    """La cabecera de una banda apuntada: lo que la fijó antes de calcularla (`plan`).

    Sus ventanas, las fechas de las descartadas y de las simuladas, en orden.

    :raises KeyError: si le falta un campo.
    """
    rows = [*event["skipped"], *event["windows"]]
    return {k: event[k] for k in HEADER_KEYS} | {"windows": [dates(w) for w in rows]}


def read_frozen(frozen_path: Path) -> tuple[bytes, dict]:
    """Lee una congelada: sus bytes y su contenido, con un id de `trials.new_id`.

    El id va a la ruta del borrador (`DRAFTS`): uno como `../x` escribiría fuera.

    :raises Refused: si su id no es uno de `trials.new_id`.
    """
    raw = frozen_path.read_bytes()
    frozen = json.loads(raw)
    frozen_id = frozen.get("id") if isinstance(frozen, dict) else None
    if not isinstance(frozen_id, str) or not trials.ID.fullmatch(frozen_id):
        raise Refused(f"{frozen_path}: {frozen_id!r} is not the id of a frozen")
    return raw, frozen


def frozen_by(frozen_path: Path, frozen_id: str, raw: bytes, root: Path) -> None:
    """Se niega si `freeze` no escribió estos bytes: solo una congelada de verdad tiene banda.

    Un solo evento `freeze` de `frozen_id` en el registro de `root` (`freeze` nunca escribe dos),
    con el sha256 de `raw`, que es el del blob de su commit. Sin esto, cualquier .json con el
    bloque `incubation` (un backtest sin contar en la M de su familia) tendría banda, y una copia
    de la congelada con otros parámetros y su id le quitaría la suya para siempre (revisor del
    paso 3, M-2).

    :raises Refused: si no.
    """
    log = trials.read(root)
    if log.problems:
        raise Refused(f"{root / trials.LOG}: {'; '.join(log.problems)}")
    events = timestamp.id_freezes(frozen_id, log)
    if len(events) != 1:
        raise Refused(
            f"{frozen_id} has {len(events)} freeze events in {root / trials.LOG}, and only a "
            "frozen that `freeze` wrote, once, gets a band"
        )
    if events[0].get("sha256") != hashlib.sha256(raw).hexdigest():
        raise Refused(
            f"{frozen_path} is not what `freeze` wrote for {frozen_id} (another sha256): "
            "restore it from git"
        )


def same_code(frozen_id: str, simulator: str, path: str, strategy: str) -> None:
    """Se niega si el simulador o la estrategia no son los de la congelada.

    El simulador, el que cargó este proceso y el del disco; la estrategia, la que este proceso
    importa (o importó pidiendo antes su hash) y la del disco.

    :raises Refused: si no lo son.
    """
    now = trials.loaded_simulator_sha256()
    if now != simulator or trials.simulator_sha256() != simulator:
        raise Refused(
            f"{frozen_id}: the simulator of today ({now}) is not the one of its result "
            f"({simulator}), and its band is computed only with that one",
            "simulator_changed",
        )
    loaded = trials.loaded_strategy_sha256(path)
    if loaded is None:
        raise Refused(
            f"the strategy {path} was imported before its hash was taken: run the "
            "band in a new process",
            "strategy_loaded",
        )
    if loaded != strategy or trials.strategy_sha256(path) != strategy:
        raise Refused(f"{frozen_id}: the code of {path} is not the frozen one", "strategy_changed")


def measure(cfg: RunConfig, run_id: str) -> dict:
    """Simula una ventana sin apuntarla y devuelve sus cifras (`figures`) y su camino (`DAYS`).

    El camino, `total_return` y `max_drawdown` de cada día de la ventana (`daily`): va al
    borrador con lo demás y, con la banda apuntada, a su archivo de `BAND_DAYS`, no a su línea.

    :raises MissingData: si le faltan datos al prepararla (`prepare`).
    :raises ValueError: si no da un `max_drawdown` (y lo que lance el runner al simular).
    """
    result = runner.simulate(prepare(cfg), run_id, pd.Timestamp.now(tz="UTC"))
    start = pd.Timestamp(ns(cfg.data.start), tz="UTC")
    path = daily(result, start, (ns(cfg.data.end) - start.value) // DAY_NS)
    return figures(result) | {DAYS: {k: path[k] for k in BAND_PATHS}}


def figures(result: runner.Result) -> dict:
    """Devuelve las cifras de un run como las del registro de pruebas: las de cada ventana.

    `total_return` y `max_drawdown` de la curva, como `trials.record_result`; `liquidated` si se
    liquidó (cuenta, como en el registro). La incubación las calcula con esta misma función
    (Inc-3): si no, los percentiles compararían cifras de otra cuenta.

    :raises ValueError: si no da un `max_drawdown`.
    """
    curve = result.equity.set_index(pd.to_datetime(result.equity.ts, utc=True)).equity
    capital = result.config.account.capital
    total, drawdown = float(curve.iloc[-1]) / capital - 1, metrics.max_drawdown(curve, capital)
    if drawdown is None or not math.isfinite(drawdown) or not math.isfinite(total):
        raise ValueError(f"total_return {total}, max_drawdown {drawdown}: not numbers")
    return {
        "status": "liquidated" if result.liquidation else "ok",
        "total_return": total,
        "max_drawdown": float(drawdown),
        "limits_skipped": result.extra_metrics.get("limits_skipped"),
        "used": trials.window(result.config.data),
        "data_read_sha256": result.data_read_sha256,
    }


def daily(result: runner.Result, start: pd.Timestamp, days: int) -> dict[str, list[float]]:
    """Devuelve el camino de un run día a día: lo que daría `figures` cortándolo en cada día.

    Una sola cuenta para la banda y la incubación (Inc-3, §3 del run 41). El día d (1..`days`)
    son las barras de la estrategia con cierre en `[start, start + d·24 h)`, como una ventana
    de d días: su `total_return` y su `max_drawdown`, con la misma función que `figures`, así que
    el último día de una ventana entera es su cifra final, exacta. `drawdown` es el de ese día
    bajo el pico, contando el capital (sube y se recupera; para la curva de la página): la regla
    sigue con `max_drawdown`. La posición 0 es el día 1.

    Solo los días completos: los que acaban en el `end` del rango usado (`result.config.data`,
    la última barra más su intervalo) o antes. Uno sin ninguna barra antes de su final (la
    incubación con un hueco al principio) es el capital: 0 en los tres.

    :param start: el inicio de la ventana o de la incubación (el cierre de su primera barra).
    :param days: los días de la ventana; los de más allá no se cuentan aunque haya barras.
    :raises ValueError: si algún día no da números (como `figures`).
    """
    curve = result.equity.set_index(pd.to_datetime(result.equity.ts, utc=True)).equity
    capital = result.config.account.capital
    complete = min(days, (ns(result.config.data.end) - start.value) // DAY_NS)
    closes = pd.DatetimeIndex(curve.index).as_unit("ns").asi8
    out: dict[str, list[float]] = {TOTAL_RETURN: [], MAX_DRAWDOWN: [], DRAWDOWN: []}
    for d in range(1, complete + 1):
        part = curve.iloc[: int(closes.searchsorted(start.value + d * DAY_NS))]
        if part.empty:
            total = deepest = below = 0.0
        else:
            last = float(part.iloc[-1])
            total, drawdown = last / capital - 1, metrics.max_drawdown(part, capital)
            if drawdown is None or not math.isfinite(drawdown) or not math.isfinite(total):
                raise ValueError(f"day {d}: total_return {total}, max_drawdown {drawdown}")
            deepest = float(drawdown)
            # Nautilus lo calcula de otro modo: el día del fondo, el suyo puede quedar un ulp
            # por debajo, y el del día nunca es más hondo que el máximo.
            below = max(last / max(capital, float(part.max())) - 1, deepest)
        out[TOTAL_RETURN].append(total)
        out[MAX_DRAWDOWN].append(deepest)
        out[DRAWDOWN].append(below)
    return out


def prepare(cfg: RunConfig) -> runner.Prepared:
    """Prepara una ventana, como `runner.prepare`.

    Lo que el runner lanza cuando le faltan datos es su `runner.MissingData` (sin barras en el
    rango, sin las de ejecución, sin funding ni proxy que lo cubra, o sin los días previos con
    que una estrategia resuelve sus parámetros, como el grid sin sus `range_days` enteros): se
    lanza como `MissingData`. Solo ese tipo (Inc-7 = b): un `ValueError` a secas, como el de una
    estrategia que rechaza sus parámetros en el precio de la ventana, o uno de sus subclases, como
    un parquet roto (`pyarrow.ArrowInvalid`) o unos bytes que no son texto, no es falta de datos,
    y pasa tal cual, como lo demás.

    También le faltan si no tiene todas sus barras de la estrategia, `(end − start) / intervalo`,
    y desde su `start` hasta su `end`: el runner simula con las que hay, y un hueco al principio,
    al final o en medio daría por entera una ventana más corta (revisor del paso 3, M-3).

    :raises MissingData: si le faltan datos.
    """
    try:
        prepared = runner.prepare(cfg)
    except runner.MissingData as exc:
        raise MissingData(f"{type(exc).__name__}: {exc}") from exc
    start, end = ns(cfg.data.start), ns(cfg.data.end)
    used = ns(prepared.used.start), ns(prepared.used.end)
    whole = (end - start) // INTERVALS[cfg.data.bar].delta.value
    if len(prepared.bars) != whole or used != (start, end):
        raise MissingData(
            f"{len(prepared.bars)} of the {whole} {cfg.data.bar} bars of the window, from "
            f"{prepared.used.start} to {prepared.used.end}: it is not whole"
        )
    return prepared


def ns(instant: str | None) -> int:
    """Pasa un instante de una ventana, en texto, a ns.

    :raises ValueError: si falta (una ventana siempre lo lleva).
    """
    if instant is None:
        raise ValueError("a window without its start or end")
    return pd.Timestamp(instant).value


def changed(catalog: Path) -> str:
    """El motivo de negarse cuando el catálogo cambió mientras se calculaba la banda."""
    return (
        f"the catalog {catalog} changed during the band (an ingest or a --pull?): a band comes "
        "from one catalog. Nothing recorded; compute it again, without writing the catalog"
    )


@contextmanager
def drafting(draft: Path) -> Iterator[None]:
    """Reserva el borrador de una banda para este proceso; un segundo se niega en vez de esperar.

    Al salir borra su candado y un `.tmp` que dejara un corte (`resumed`): no quedan restos en
    `DRAFTS`. Como el candado se borra, quien lo abrió justo antes comprueba que sigue siendo el
    del disco; si no, otro proceso podría tener a la vez el nuevo.
    """
    trials.not_from_a_test()
    draft.parent.mkdir(parents=True, exist_ok=True)
    lock = draft.with_suffix(".lock")
    with open(lock, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused(f"another band of {draft.stem} is running ({f.name})") from None
        try:
            ours = os.path.samestat(os.fstat(f.fileno()), lock.stat())
        except FileNotFoundError:
            ours = False
        if not ours:  # sin borrarlo: el del disco, si lo hay, es de otro
            raise Refused(f"another band of {draft.stem} just ended: compute it again")
        try:
            yield
        finally:
            lock.unlink(missing_ok=True)  # aún con él: nadie lo tiene a la vez
            temporary(draft).unlink(missing_ok=True)


def temporary(draft: Path) -> Path:
    """El archivo con que `resumed` reescribe el borrador antes de cambiarlo por él."""
    return draft.with_name(draft.name + ".tmp")


def resumed(draft: Path, header: dict) -> list[dict]:
    """Devuelve las ventanas ya hechas del borrador, si su cabecera es idéntica a `header`.

    Si no lo es (otro catálogo, otro código, otra lista de ventanas…), o no se lee, lo empieza de
    nuevo. Una línea a medias por un corte, y las que la sigan, se descartan: esas ventanas se
    repiten. Deja el borrador con la cabecera y lo reutilizado.
    """
    wanted = json.loads(json.dumps(header))
    done: list[dict] = []
    lines = draft.read_bytes().splitlines() if draft.exists() else []
    try:
        if lines and json.loads(lines[0]) == {"header": wanted}:
            for k, raw in enumerate(lines[1:]):
                row = json.loads(raw)
                if not isinstance(row, dict) or row.pop("k", None) != k:
                    break
                done.append(row)
    except ValueError:  # la línea a medias (o bytes que no son texto): de ahí en adelante, no
        pass
    temp = temporary(draft)
    with open(temp, "wb") as f:
        for item in [{"header": wanted}, *({"k": k, **r} for k, r in enumerate(done))]:
            f.write((json.dumps(item) + "\n").encode())
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, draft)
    return done


def keep(draft: Path, row: dict) -> None:
    """Añade al borrador una ventana hecha, ya en disco antes de seguir."""
    with open(draft, "ab") as f:
        f.write((json.dumps(row) + "\n").encode())
        f.flush()
        os.fsync(f.fileno())


def write_days(
    root: Path, frozen_id: str, days: int, windows: list[dict], paths: Sequence[dict | None]
) -> str:
    """Escribe el camino de cada día de cada ventana de la banda (§3) y devuelve su sha256.

    En su temporal, `<root>/band-days/.<frozen_id>.json.tmp` (con punto: la foto del registro no
    lo lleva), entero, en JSON compacto: `frozen_id`, `days` y `windows`, en el orden de las de
    la banda, cada una con su `index` (su posición en `windows` de la línea de la banda), su
    `start` y sus `total_return` y `max_drawdown` de cada día (`daily`). Va aparte y no en la
    línea: serían 1-2,5 MB en la cadena y en cada foto. La línea lleva su sha256, así que el ancla
    de la línea (Inc-2) lo cubre; `chain.band_days` lo lee y lo coteja.

    Su nombre, `<frozen_id>.json`, solo se lo da `settle_days`, con la línea ya apuntada: así un
    camino sin su línea (un corte, o un `append` que se niega) nunca entra en una foto, que luego
    no dejaría cambiarlo (revisor de la tanda A, M-1). Un temporal que ya estuviera se reescribe:
    sin su línea, no es de ninguna banda.

    :param windows: las ventanas simuladas, como irán en la línea.
    :param paths: el camino de cada una, del borrador.
    :raises Refused: si a una le falta su camino o no tiene `days` días.
    """
    out = []
    for k, (w, path) in enumerate(zip(windows, paths, strict=True)):
        if not isinstance(path, dict) or any(len(path.get(m) or []) != days for m in BAND_PATHS):
            raise Refused(
                f"window {k} of the band of {frozen_id} ({w['start']}) has no path of {days} days "
                "in its draft: nothing recorded"
            )
        out.append({"index": k, "start": w["start"]} | {m: path[m] for m in BAND_PATHS})
    data = json.dumps(
        {"frozen_id": frozen_id, "days": days, "windows": out}, separators=(",", ":")
    ).encode()
    temp = days_temporary(root, frozen_id)
    temp.parent.mkdir(parents=True, exist_ok=True)
    with open(temp, "wb") as f:
        f.write(data + b"\n")
        f.flush()
        os.fsync(f.fileno())
    return hashlib.sha256(data + b"\n").hexdigest()


def days_temporary(root: Path, frozen_id: str) -> Path:
    """El temporal del camino diario de la banda de `frozen_id`, hasta que su línea se apunta."""
    return root / BAND_DAYS / f".{frozen_id}.json.tmp"


def settle_days(root: Path, frozen_id: str, days_sha256: str) -> None:
    """Da su nombre al camino diario de la banda de `frozen_id`, si su temporal es el de su línea.

    Lo llama `compute` justo tras apuntar la línea y, por si un corte cayó entre las dos cosas,
    `find` en cada llamada: un temporal cuyo sha256 es el `days_sha256` de la línea ya es de su
    banda. Uno que no casa se queda donde está (con punto, la foto no lo lleva).
    """
    temp = days_temporary(root, frozen_id)
    try:
        data = temp.read_bytes()
    except FileNotFoundError:
        return
    if hashlib.sha256(data).hexdigest() == days_sha256:
        os.replace(temp, root / BAND_DAYS / f"{frozen_id}.json")


def append(event: dict, root: Path) -> dict:
    """Añade un evento a `incubation.jsonl`, encadenado como el registro de pruebas.

    Con versión, hora y el sha256 de la línea anterior (`prev`), bajo candado (`trials.write`).

    Nunca empieza sola una cadena perdida (`not_lost`), ni sigue una que no sale de sus fotos
    (`chain.not_grown`).

    :returns: la línea escrita.
    :raises Refused: si la última línea no es un evento o no acaba en salto de línea, como
        `trials.write`; si la cadena falta o está vacía y una foto del registro la tenía; o, en
        el registro común, si no empieza por la de cada foto (`chain.not_grown`).
    """
    trials.not_from_a_test()
    if not (root / LOG).exists():
        not_lost(root)  # antes de crearla: si no, quedaría una vacía
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / LOG, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    with os.fdopen(fd, "r+b") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        prev = trials.last_line(f)
        if prev is None:
            not_lost(root)  # también vaciada a 0 bytes
        # Recortada o restaurada de una copia vieja: lo que se añada sería elegir (otra banda,
        # otra semilla; revisor del 4b, m-3). Solo en el común, como `not_lost`.
        if trials.is_common(root) and (problem := chain.not_grown(root, store.REPO)):
            raise Refused(problem)
        # Una línea a medias (un corte al escribir), basura o sin su salto: la nueva se le pegaría.
        if problem := trials.tail_problem(f, prev):
            raise Refused(
                f"the last line of {root / LOG} {problem} (cut while writing?): nothing "
                'appended. Repair it by hand (docs/backtest.md, "Lo que no cubre")'
            )
        line = {
            "v": trials.VERSION,
            "at": pd.Timestamp.now(tz="UTC").isoformat(),
            **event,
            "prev": hashlib.sha256(prev).hexdigest() if prev else None,
        }
        f.write((json.dumps(line, ensure_ascii=False) + "\n").encode())
        f.flush()
        os.fsync(f.fileno())
    return line


def not_lost(root: Path, repo: Path | None = None) -> None:
    """Falla si la cadena de `root` va a empezar de cero y una foto del registro ya la tenía.

    La primera línea de la cadena sí se escribe sola (antes de la primera banda no hay nada que
    perder), pero no la de una cadena perdida: sin su banda, `compute` calcularía otra con el
    catálogo de ese día, que es elegir entre bandas, y con ella se irían el arranque, los `check`
    y el veredicto de `incubate` (revisor del paso 3, M-4). Solo en el registro común
    (`trials.is_common`), el único con fotos (scripts/snapshot-registry.sh): los de los tests y el
    de ejemplo empiezan solos. Lo pesimista: si git no dice qué fotos hay, tampoco se empieza.

    :param repo: el checkout en cuyo git están las fotos; por defecto, este.
    Una foto con la cadena vacía (0 bytes: un corte entre crearla y escribir su primera línea)
    no la tenía: no hay nada que perder, y contarla la bloquearía para siempre (revisor del 4b,
    m-2; scripts/snapshot-registry.sh ya no la copia vacía).

    :raises Refused: si alguna foto (`trials.snapshots`) lleva la cadena no vacía, o no se sabe.
    """
    repo = repo or store.REPO
    if not trials.is_common(root, repo):
        return
    path = f"{timestamp.SNAPSHOT_DIR}/{LOG}"
    try:
        found = trials.snapshots(repo, trials.own_git(repo, "remote").split())
        kept = [
            ref
            for ref in found
            if trials.own_git(repo, "ls-tree", ref, "--", path)
            and int(trials.own_git(repo, "cat-file", "-s", f"{ref}:{path}")) > 0
        ]
    except (OSError, subprocess.CalledProcessError) as exc:
        raise Refused(
            f"no {root / LOG}, and git cannot say whether a snapshot of the registry has one "
            f"({type(exc).__name__}: {exc}): without knowing it, none is started. Fix git first"
        ) from exc
    if kept:
        raise Refused(
            f"no {root / LOG} (missing or empty), but the snapshot of the registry has one "
            f"({', '.join(kept)}): the chain of the incubations was lost, and it is never started "
            f"again from zero (another band would be computed). Restore it from the snapshot: "
            f"git show {kept[0]}:{path} > {root / LOG}"
        )


@dataclass(frozen=True)
class Recorded:
    """Una banda apuntada en `incubation.jsonl` y el sha256 de su línea (irá en el veredicto)."""

    event: dict
    line_sha256: str


def bands_of(frozen_id: str, root: Path) -> list[Recorded]:
    """Devuelve las bandas apuntadas de la congelada `frozen_id`, sin comprobarlas.

    :raises Refused: si la cadena de `incubation.jsonl` no cuadra.
    """
    read = chain.read(root)
    if read.problems:
        raise Refused(f"{root / LOG}: {'; '.join(read.problems)}")
    # Sin problemas, cada línea es un evento: los dos van a la par.
    return [
        Recorded(e, h)
        for e, h in zip(read.events, read.hashes, strict=True)
        if e.get("event") == chain.BAND and e.get("frozen_id") == frozen_id
    ]


def find(frozen_path: Path, repo: Path = store.REPO, root: Path | None = None) -> Recorded:
    """Devuelve la banda de la congelada `frozen_path`, comprobada; la que usará el juez.

    La única apuntada para su id, de este mismo .json (su sha256), con su estrategia, el
    simulador y el bloque `reference` sellados, la huella del catálogo, su `catalog_start` igual
    al del catálogo de hoy y su `catalog_end` no más allá del de hoy, y las ventanas que da la
    regla desde ellos: primero las descartadas (`skipped`), cada una con su motivo, y luego las
    de la banda, al menos una, todas con sus cifras, `ok` o `liquidated`, con su rango entero y
    su `data_read_sha256`. Así las descartadas son de verdad las primeras, seguidas (Inc-6 = b).
    Y su camino diario, aquí y con el sha256 de su línea (`days_held`). Lo que solo se ve
    recalculando (unas cifras cambiadas, una cola quitada bajando
    `catalog_end`, un motivo inventado) no lo ve: docs/backtest.md, "Lo que no cubre".

    :returns: la banda y el sha256 de su línea.
    :raises Refused: si no la hay, hay más de una, está mal formada o no cuadra; dice por qué.
    """
    root = root or trials.location()
    raw, frozen = read_frozen(frozen_path)
    frozen_id, ref = frozen["id"], frozen["incubation"]["reference"]
    found = bands_of(frozen_id, root)
    if len(found) != 1:
        raise Refused(
            f"{frozen_id} has {len(found)} bands in {root / LOG}: it must have one", "band_invalid"
        )
    (recorded,) = found
    today = catalog_span(repo / ref["catalog"], ref["instrument"], frozen["config"]["data"]["bar"])
    try:
        problems = band_problems(recorded.event, raw, frozen, today)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:  # ValueError: una fecha
        raise Refused(
            f"the band of {frozen_id} is malformed ({type(exc).__name__}: {exc})", "band_invalid"
        ) from exc
    if problems:
        raise Refused(
            f"the band of {frozen_id} does not hold: {', '.join(problems)}", "band_invalid"
        )
    days_held(root, frozen_id, recorded)
    return recorded


def days_held(root: Path, frozen_id: str, recorded: Recorded) -> None:
    """Comprueba que el camino diario de la banda `recorded` está aquí, con el sha256 de su línea.

    En cada llamada, no solo en el veredicto que cierra (revisor de la tanda A, M-1): uno perdido
    o retocado se ve el primer día, cuando la foto aún lo trae, y no el 182, cuando ya no tiene
    arreglo. Antes, le da su nombre si un corte lo dejó en su temporal (`settle_days`).

    :raises Refused: `band_invalid`, si falta, es otro o no casa con las ventanas de la banda,
        con la orden que lo restaura de la foto del registro.
    """
    settle_days(root, frozen_id, recorded.event["days_sha256"])
    try:
        chain.band_days(frozen_id, root)
    except ValueError as exc:
        started = chain.of(frozen_id, chain.read(root)).start is not None
        lost = timestamp.STARTED if started else f"to incubate, {timestamp.AGAIN}"
        raise Refused(
            f"the band of {frozen_id} does not hold: {exc}. If no snapshot of the registry has "
            f"the one its band records (lost or changed before its first snapshot), its band "
            f"cannot be checked: {lost}",
            "band_invalid",
        ) from None


def band_problems(
    band: dict, raw: bytes, frozen: dict, today: tuple[pd.Timestamp, pd.Timestamp]
) -> list[str]:
    """Dice qué no cuadra en la banda apuntada `band` de la congelada `frozen` (sus bytes, `raw`).

    :param today: el principio y el fin del catálogo de hoy (`catalog_span`).
    :raises KeyError, TypeError, ValueError, AttributeError: si está mal formada.
    """
    ref = frozen["incubation"]["reference"]
    first, end = (pd.Timestamp(band[k]) for k in ("catalog_start", "catalog_end"))
    rule = [w.to_dict() for w in windows(first, end, ref["every_days"], ref["days"])]
    simulated = band["windows"]
    return [
        what
        for what, wrong in (
            ("it is of another .json", band["frozen_sha256"] != hashlib.sha256(raw).hexdigest()),
            ("another strategy", band["strategy_sha256"] != frozen["strategy_sha256"]),
            ("another simulator", band["simulator_sha256"] != ref["simulator_sha256"]),
            ("another reference block", band["reference"] != ref),
            ("no print of the catalog", not isinstance(band["data"], list) or not band["data"]),
            (
                "other windows than its rule, the skipped ones first",
                [dates(w) for w in [*band["skipped"], *simulated]] != rule,
            ),
            (
                "a skipped window without its reason",
                not all(isinstance(w.get(ERROR), str) and w[ERROR] for w in band["skipped"]),
            ),
            ("no window in the band", not simulated),
            (
                "a window without its figures",
                not all(
                    isinstance(w.get(m), float) and math.isfinite(w[m])
                    for w in simulated
                    for m in ("total_return", "max_drawdown")
                ),
            ),
            (
                "a window neither ok nor liquidated",
                not all(w.get("status") in ("ok", "liquidated") for w in simulated),
            ),
            (
                "a window that did not use its whole range",
                not all(w.get("used") == dates(w) for w in simulated),
            ),
            (
                "a window without its data_read_sha256",
                not all(
                    isinstance(w.get("data_read_sha256"), str)
                    and SHA256.fullmatch(w["data_read_sha256"])
                    for w in simulated
                ),
            ),
            (
                "no days_sha256 of its daily paths",
                not isinstance(band.get("days_sha256"), str)
                or not SHA256.fullmatch(band["days_sha256"]),
            ),
            ("the catalog starts elsewhere now", first != today[0]),
            ("a catalog_end after the end of the catalog of today", end > today[1]),
        )
        if wrong
    ]


def dates(window: dict) -> dict:
    """Las fechas de una ventana apuntada: su `start` y su `end`."""
    return {"start": window["start"], "end": window["end"]}
