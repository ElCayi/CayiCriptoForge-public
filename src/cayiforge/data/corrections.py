"""Lo que la ingesta de Binance resuelve sola: lo que comparten sus reglas.

La idea: comprobar, aplicar y dejar escrito lo que se puede verificar con
una segunda fuente independiente; ante lo que no hay con qué comprobar, parar. La raíz de
confianza son los trades diarios de Binance (docs/datos.md, "Lo que la ingesta resuelve sola").

Las reglas, cada una en su módulo:
- republished.py: un zip que Binance ha republicado (publica otro CHECKSUM que el fijado).
- discrepancies.py: una diferencia nueva del testigo.
- zip_versions.py: dónde se baja aparte la versión nueva de un zip y cómo se leen las dos.

Aquí, lo que comparten: la ingesta en curso con sus topes (`Run`, `Limits`), lo que para el par
(`Stop`), lo leído del par (`Reading`) y un día hecho con sus trades (`day_from_trades`).

Todo cambio en `binance-state/` se cierra con un commit.
"""

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd
from nautilus_trader.model.data import FundingRateUpdate

from cayiforge.data import binance, binance_state, ledger, witness

ONE_DAY = pd.Timedelta("1D")
# El registro de lo que hace sola la ingesta de Binance, en la caché (solo se le añade, como
# los de ledger.py): de él salen el tope de republicados y el informe mensual (report.py).
EVENTS = "binance-events.jsonl"
# Los caracteres de control (C0, DEL y C1, donde están las secuencias ANSI de una terminal).
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def one_line(text: object) -> str:
    """Aplana un texto de fuera (Binance, sus archivos, el registro) para una línea de Markdown.

    Sin saltos de línea ni caracteres de control, y sin comillas invertidas: así no puede abrir
    un encabezado, un bloque de código ni una opción falsa en un expediente o en el informe
    (D-1 del revisor-b, tanda 2). El texto sigue legible: cada racha de espacios queda en uno.
    """
    return " ".join(CONTROL.sub(" ", str(text)).split()).replace("`", "'")


@dataclass(frozen=True)
class Limits:
    """Los topes de la ingesta de Binance (Cayi, 2026-11-27, T-1: los tres, tal cual)."""

    republished: int = 10  # zips republicados en `window`, contando los de ingestas anteriores
    window: pd.Timedelta = pd.Timedelta("7D")
    trades_bytes: int = 300_000_000  # trades que bajar para comprobar, por ingesta
    trades_days: int = 10
    free_bytes: int = 10_000_000_000  # lo que tiene que quedar libre en el disco tras bajar


class CapReached(Exception):
    """Se llegó a un tope de la ingesta: lo que falte, en la siguiente.

    `cap` dice cuál: "republished", "trades" o "disk".
    """

    def __init__(self, message: str, cap: str) -> None:
        super().__init__(message)
        self.cap = cap


def free_bytes(path: Path) -> int:
    """Los bytes libres del disco de `path` (o del primero de sus padres que exista)."""
    where = next(p for p in (path, *path.parents) if p.exists())
    return shutil.disk_usage(where).free


@dataclass
class Run:
    """Una ingesta de Binance: su caché, su hora, sus topes y lo que lleva bajado para comprobar.

    Es la misma para los dos pares: los topes de trades son por ingesta.
    """

    raw_dir: Path
    now: pd.Timestamp
    limits: Limits = field(default_factory=Limits)
    trades_bytes: int = 0
    trades_days: int = 0
    # Los pares cuyo catálogo puede estar a medias, con la hora del corte (`ingest`).
    half_written: dict[str, str] = field(default_factory=dict)

    @property
    def today(self) -> str:
        """El día de la ingesta ("AAAA-MM-DD"), para los porqués que escribe."""
        return f"{self.now:%Y-%m-%d}"

    def log(self, kind: str, symbol: str, **fields: object) -> None:
        """Añade un apunte al registro (`EVENTS`)."""
        record = {"time": self.now.isoformat(), "kind": kind, "symbol": symbol, **fields}
        ledger.append(self.raw_dir / EVENTS, record)

    def recent_republished(self) -> set[tuple[str, str]]:
        """Los zips republicados (clave, sha256 nuevo) apuntados en la ventana del tope."""
        since = self.now - self.limits.window
        return {
            (e["key"], e["published"])
            for e in ledger.read(self.raw_dir / EVENTS)
            if e.get("kind") == "republished" and pd.Timestamp(e["time"]) >= since
        }

    def check_disk(self, size: int) -> None:
        """Para si, tras bajar `size` bytes, quedarían menos de `limits.free_bytes` libres.

        :raises CapReached: si es así.
        """
        free = free_bytes(self.raw_dir)
        if free - size < self.limits.free_bytes:
            raise CapReached(
                f"the disk would be left with {(free - size) / 1e9:.1f} GB free, under the "
                f"{self.limits.free_bytes / 1e9:.0f} GB floor",
                "disk",
            )

    def charge_trades(self, key: str, size: int) -> None:
        """Cuenta unos trades que hay que bajar para comprobar, si caben en los topes.

        :raises CapReached: si pasarían de `limits.trades_days` días o `limits.trades_bytes`.
        """
        days, total = self.trades_days + 1, self.trades_bytes + size
        if days > self.limits.trades_days or total > self.limits.trades_bytes:
            raise CapReached(
                f"downloading {key} ({size / 1e6:.0f} MB) would pass this ingest's cap of "
                f"{self.limits.trades_days} days and {self.limits.trades_bytes / 1e6:.0f} MB of "
                f"trades (it has {self.trades_days} days, {self.trades_bytes / 1e6:.0f} MB)",
                "trades",
            )
        self.check_disk(size)
        self.trades_days, self.trades_bytes = days, total


@dataclass
class Stop:
    """Algo que la ingesta no puede resolver sola: para el par y lo explica.

    :param kind: qué paró: "republished" (un zip republicado), "witness" (el testigo), "cap" (un
        tope), "shorter" (un 1m más corto que el catálogo), "error" (un fallo al leer),
        "half-written" (un fallo al escribir), "unfinished" (una aceptación cortada que no se puede
        terminar) o "undone" (una aceptación que una persona deshizo después). `resolve.KINDS`
        lo explica en el expediente.
    :param summary: una línea, en inglés como los avisos.
    :param evidence: las cifras que lo justifican, una por línea.
    :param keys: los zips que toca, si alguno.
    :param data: lo que necesitan sus opciones (`resolve.options_for`): el sha256 nuevo de un
        zip, las diferencias del testigo, qué tope…
    """

    kind: str
    summary: str
    evidence: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    data: dict = field(default_factory=dict)


def pin_only_stop(change: binance.Republication, evidence: list[str] | None = None) -> Stop:
    """La parada de un zip republicado del que solo queda la huella: no hay con qué comparar.

    :param evidence: los republicados vistos hasta entonces, si no es solo este.
    """
    return Stop(
        "republished",
        f"Binance republished {change.key}, and only its pin is left to compare with",
        evidence or [str(change)],
        [change.key],
        {
            "key": change.key,
            "pinned": change.pinned,
            "published": change.published,
            "kept": False,
        },
    )


@dataclass
class Outcome:
    """Lo que pasó en la ingesta de un par: lo que para, y una línea por cada cosa resuelta."""

    stops: list[Stop] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    changed_data: bool = False  # se aceptó algo que cambia lo que se lee: hay que releer


@dataclass
class Reading:
    """Lo que la ingesta lee de un par antes de escribir nada.

    `keys` son los zips de 1m (`binance.available_zips`) y `months`, los meses con zip mensual;
    `candles` y `repaired`, el 1m ya rehecho y una línea por día rehecho (`binance.load_1m`);
    `published`, las velas de 1h y 1d de Binance, y `found`, `compared` y `counts`, lo que da el
    testigo con ellas (`witness.compare`).
    """

    keys: list[str]
    months: set[str]
    candles: pd.DataFrame
    repaired: list[str]
    funding: list[FundingRateUpdate]
    published: dict[str, pd.DataFrame]
    found: dict[witness.Candle, witness.Difference]
    compared: set[witness.Candle]
    counts: dict[str, int]

    def judge(self, symbol: str, state: binance_state.State) -> tuple[list[str], str]:
        """Lo que el testigo no explica con las excepciones de `state`, y su resumen."""
        return witness.judge(
            symbol,
            self.candles,
            self.months,
            self.found,
            self.compared,
            self.counts,
            state.witness_exceptions(),
        )


def read(symbol: str, cache: binance.Cache, state: binance_state.State) -> Reading:
    """Lee el par entero, como la ingesta: el 1m rehecho, el funding y el testigo."""
    keys = binance.available_zips(symbol)
    candles, repaired = binance.load_1m(symbol, keys, cache, state.repairs_of(symbol))
    funding = binance.funding_updates(symbol, cache, binance.instrument(symbol))
    published = witness.published(symbol, cache)
    found, compared, counts = witness.compare(candles, published)
    months = binance.monthly_months(keys)
    return Reading(keys, months, candles, repaired, funding, published, found, compared, counts)


def unlogged(raw_dir: Path) -> list[str]:
    """Lo que la ingesta dejó en `raw_dir` y su registro (`EVENTS`) no nombra.

    Cada expediente de `binance-stops/` y cada versión apartada en `superseded/` o `rejected/`
    tiene su apunte. Si falta alguno, el registro se perdió o se recortó (D7 del revisor, tanda 2):
    eso no puede pasar en silencio, aunque el tope ya se cuente también desde
    `binance-state/republications.txt`. Se comparan
    desde la carpeta (`binance-stops/…`, `superseded/…`), así que da igual desde dónde se lanzó.

    :returns: las rutas sin apunte, relativas a `raw_dir`.
    """
    named = set()
    for event in ledger.read(raw_dir / EVENTS):
        for field_name in ("dossier", "superseded", "kept_at"):
            text = str(event.get(field_name) or "")
            for folder in ("binance-stops/", "superseded/", "rejected/"):
                if folder in text:
                    named.add(text[text.rindex(folder) :])
    found = [
        *(raw_dir / "binance-stops").glob("*.md"),
        *(raw_dir / "superseded").glob("*/data/**/*.zip"),
        *(raw_dir / "rejected").glob("*/data/**/*.zip"),
    ]
    return sorted(
        rel for rel in (p.relative_to(raw_dir).as_posix() for p in found) if rel not in named
    )


def unlogged_warning(raw_dir: Path) -> str | None:
    """El aviso de `unlogged`, si hay algo sin apunte."""
    missing = unlogged(raw_dir)
    if not missing:
        return None
    return (
        f"NOTE: {raw_dir / EVENTS} does not mention {len(missing)} things the Binance ingest left "
        f"in {raw_dir} (e.g. {missing[0]}): it was lost or cut short. The cap of republished "
        "zips and the monthly report still count what binance-state/republications.txt keeps "
        "(republished, accepted, rejected), but the stops, the rebuilt days and the reasons it "
        "had are gone from the report. Restore it from a backup if there is one."
    )


def day_from_trades(
    symbol: str, candles: pd.DataFrame, day: pd.Timestamp, cache: binance.Cache, run: Run
) -> pd.DataFrame:
    """Las 1440 velas de 1m de `day` hechas con sus trades; la víspera, de `candles`.

    Si no estaban en la caché, cuentan para los topes de trades de la ingesta (`Run`).

    :raises CapReached: si no caben.
    """
    key = binance.DAILY_KEYS["trades"].format(symbol=symbol, day=f"{day:%Y-%m-%d}")
    if not (cache.raw_dir / key).exists():
        run.charge_trades(key, binance.size_of(key))
    data = cache.fetch(key)
    before = candles.close[candles.index < day]
    return binance.trades_to_1m(data, day, float(before.iloc[-1]) if len(before) else float("nan"))


def on_day(found: dict, day: pd.Timestamp) -> dict:
    """Lo que encontró el testigo en las velas que abren en `day`."""
    return {k: v for k, v in found.items() if k[1].normalize() == day}
