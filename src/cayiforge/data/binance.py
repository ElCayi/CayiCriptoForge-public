"""Velas de 1m y funding de los perpetuos de BTC de Binance (futuros USD-M), de data.binance.vision.

Se publican en zips mensuales, más zips diarios para los días que aún no cubre ningún mensual (el
mes en curso y, en BTCUSDT, el 2019-12-31 anterior a su primer mensual). Cada zip lleva al lado un
.CHECKSUM (sha256); un archivo cuyo hash no coincide se rechaza. Los zips se guardan en el
directorio raw, con el .CHECKSUM de cuando se bajaron como huella fija. Cada ejecución vuelve a
pedir los CHECKSUM, que son pequeños, y solo descarga los zips nuevos: si Binance republica uno ya
guardado, no se pisa (`fetch`); la ingesta lo resuelve si tiene con qué comprobarlo
(republished.py), y si no, para.

Unos pocos días, nombrados en `binance-state/repairs.json` (`binance_state`), se rehacen con un
archivo diario porque el mensual los trae mal (`repair`). Y el 1m, ya rehecho, se compara con las
velas de 1h y 1d que publica Binance (el testigo, en witness.py).
"""

import hashlib
import http.client
import io
import re
import sys
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING
from xml.etree import ElementTree

import pandas as pd
from nautilus_trader.model.currencies import BTC, USDC, USDT
from nautilus_trader.model.data import FundingRateUpdate
from nautilus_trader.model.identifiers import InstrumentId, Symbol
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Price, Quantity

from cayiforge.data.bars import OHLCV
from cayiforge.data.catalog import fsync

if TYPE_CHECKING:
    from cayiforge.data.binance_state import Pins

BASE_URL = "https://data.binance.vision"
LIST_URL = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
KLINES_PREFIX = "data/futures/um/{period}/klines/{symbol}/1m/"
FUNDING_PREFIX = "data/futures/um/monthly/fundingRate/{symbol}/"  # solo mensual, desde 2020-01
DAILY_KEYS = {
    "klines": "data/futures/um/daily/klines/{symbol}/1m/{symbol}-1m-{day}.zip",
    "trades": "data/futures/um/daily/trades/{symbol}/{symbol}-trades-{day}.zip",
}
COLUMNS = ["open_time", "open", "high", "low", "close", "volume", "close_time"]
TRADE_COLUMNS = ["id", "price", "qty", "quote_qty", "time", "is_buyer_maker"]
ONE_MINUTE = pd.Timedelta("1min")
# Segundos sin respuesta antes de rendirse, como liqmap: son unas 530 peticiones seguidas con el
# catálogo reservado, y sin tiempo límite una conexión colgada no acabaría nunca.
TIMEOUT_S = 60
SHA256 = re.compile(r"[0-9a-f]{64}")
# Lo que publica Binance en sus claves: letras, cifras, `.`, `_`, `-` y `/`. Nada que un shell
# interprete: los comandos de los expedientes las llevan (D4 del revisor, tanda 2).
KEY = re.compile(r"data/[A-Za-z0-9._/-]+")
# Topes frente a un servidor suplantado que mandara un archivo enorme (cuadra con su CHECKSUM,
# que viene del mismo sitio). Medido el 2026-11-26 en los 5.252 zips de data/raw: el mayor zip, 84
# MB, y su CSV, 492 MB (los trades del 2022-06-18 de BTCUSDT). Unas 6 y 4 veces eso, de margen
# para días con más operaciones; el CSV se descomprime entero en memoria, así que no más.
MAX_DOWNLOAD_BYTES = 512_000_000
MAX_CSV_BYTES = 2_000_000_000
# Lo que lanza la descarga o la lectura antes de escribir el catálogo: un zip sin huella, dañado o
# que no cuadra, un CHECKSUM que no lo es, una clave que no vale, un listado truncado
# (ValueError); la red (OSError, HTTPException); un listado que no es XML (ParseError); un zip que
# cuadra con su CHECKSUM pero no se puede abrir (BadZipFile, zlib.error).
READ_ERRORS = (
    ValueError,
    OSError,
    http.client.HTTPException,
    ElementTree.ParseError,
    zipfile.BadZipFile,
    zlib.error,
)


# Moneda de cotización y tick de precio por símbolo (fapi exchangeInfo). El tick de BTCUSDT hoy es
# 0.10, pero su primera historia cotiza en céntimos: se quedan dos decimales para no redondearla.
SYMBOLS = {"BTCUSDT": (USDT, "0.01"), "BTCUSDC": (USDC, "0.1")}


def instrument(symbol: str) -> CryptoPerpetual:
    """Construye el perpetuo con las especificaciones de Binance (lote de 0.001 en ambos).

    Las comisiones son cero a propósito: pertenecen a la configuración del backtest, no a los datos.
    """
    quote, tick = SYMBOLS[symbol]
    return CryptoPerpetual(
        instrument_id=InstrumentId.from_str(f"{symbol}-PERP.BINANCE"),
        raw_symbol=Symbol(symbol),
        base_currency=BTC,
        quote_currency=quote,
        settlement_currency=quote,
        is_inverse=False,
        price_precision=len(tick.split(".")[1]),
        size_precision=3,
        price_increment=Price.from_str(tick),
        size_increment=Quantity.from_str("0.001"),
        margin_init=Decimal(0),
        margin_maint=Decimal(0),
        maker_fee=Decimal(0),
        taker_fee=Decimal(0),
        ts_event=0,
        ts_init=0,
    )


def list_zips(symbol: str, period: str, name_prefix: str = "") -> list[str]:
    """Lista las claves de los zips de velas de 1m de `period` ("monthly" o "daily")."""
    return list_keys(KLINES_PREFIX.format(period=period, symbol=symbol) + name_prefix)


class TruncatedListing(ValueError):
    """S3 ha cortado un listado en 1000 claves: faltarían las demás."""


def list_keys(prefix: str) -> list[str]:
    """Lista las claves de los zips publicados bajo `prefix`, en orden.

    :raises TruncatedListing: si S3 trunca el listado (más de 1000 claves); hay que afinar el
        prefijo.
    """
    with urllib.request.urlopen(f"{LIST_URL}?prefix={prefix}", timeout=TIMEOUT_S) as resp:
        root = ElementTree.fromstring(resp.read())
    ns = {"s3": root.tag.split("}")[0].strip("{")}
    if root.findtext("s3:IsTruncated", namespaces=ns) == "true":
        raise TruncatedListing(f"The S3 listing of {prefix} is truncated; narrow the prefix")
    keys = [k.text or "" for k in root.iterfind("s3:Contents/s3:Key", ns)]
    for key in keys:
        if not key.startswith(prefix):
            raise ValueError(f"The S3 listing of {prefix} has a key outside it: {key!r}")
        check_key(key)
    return sorted(k for k in keys if k.endswith(".zip"))


def check_key(key: str) -> None:
    """Comprueba que `key` es una ruta de data.binance.vision que se queda dentro del raw.

    Con `raw_dir / key`, una clave absoluta o con `..` (de un listado suplantado) escribiría
    fuera.

    Y que solo lleva lo que publica Binance (`KEY`): una clave suplantada con `;`, `$` o `|`
    acabaría en los comandos de un expediente, que copia una persona o ejecuta un programa.

    :raises ValueError: si no empieza por `data/`, lleva algo más que letras, cifras, `.`, `_`,
        `-` y `/`, o lleva `..`.
    """
    if not KEY.fullmatch(key) or ".." in Path(key).parts:
        raise ValueError(f"Not a data.binance.vision key that stays inside the raw dir: {key!r}")


def available_zips(symbol: str) -> list[str]:
    """Lista todos los zips mensuales, más los diarios del mes justo antes y justo después."""
    monthly = list_zips(symbol, "monthly")
    months = [month_of(k) for k in monthly]
    daily = [
        list_zips(symbol, "daily", f"{symbol}-1m-{m.strftime('%Y-%m')}")
        for m in (months[0] - 1, months[-1] + 1)
    ]
    return daily[0] + monthly + daily[1]


def monthly_months(keys: list[str]) -> set[str]:
    """Los meses ("2024-05") de los zips mensuales que hay entre `keys` (de `available_zips`)."""
    return {f"{month_of(k):%Y-%m}" for k in keys if "/monthly/" in k}


def month_of(key: str) -> pd.Period:
    """Saca el mes de la clave de un zip mensual (`…-2024-05.zip`).

    :raises ValueError: si la clave no acaba así.
    """
    match = re.search(r"(\d{4}-\d{2})\.zip$", key)
    if match is None:
        raise ValueError(f"Not a monthly zip key: {key}")
    return pd.Period(match.group(1), "M")


def sha256_of(checksum_text: str, what: str = "the CHECKSUM") -> str:
    """Saca el sha256 del texto de un .CHECKSUM de Binance (`<sha256>  <nombre>`).

    :param what: qué archivo es, para el mensaje.
    :raises ValueError: si no empieza por un sha256 (64 cifras hexadecimales): vacío, a medias o
        una página de error servida como si fuera el CHECKSUM.
    """
    words = checksum_text.split()
    if not words or not SHA256.fullmatch(words[0].lower()):
        raise ValueError(f"{what} does not start with a sha256: {checksum_text[:60]!r}")
    return words[0].lower()


def verify(zip_bytes: bytes, checksum_text: str, what: str = "the CHECKSUM") -> None:
    """Comprueba el sha256 de `zip_bytes` contra el texto de un .CHECKSUM de Binance.

    :param what: qué CHECKSUM es, para el mensaje (`sha256_of`).
    :raises ValueError: si no coincide, o el CHECKSUM no lo es.
    """
    expected = sha256_of(checksum_text, what)
    actual = hashlib.sha256(zip_bytes).hexdigest()
    if actual != expected:
        raise ValueError(f"sha256 mismatch: expected {expected}, got {actual}")


class CutDownload(OSError):
    """Una descarga llegó más corta que su Content-Length: se cortó la conexión."""


def download(key: str) -> bytes:
    """Descarga `key` de data.binance.vision, sin comprobar más que su tamaño.

    Leyendo con tope, Python ya no lanza `IncompleteRead` si la conexión se corta: devuelve lo que
    llegó. Por eso se compara con el Content-Length, cuando lo hay; si no, el zip cortado no
    cuadraría con su sha256 y pararía igual, pero el aviso culparía a Binance.

    :raises ValueError: si pasa de `MAX_DOWNLOAD_BYTES`.
    :raises CutDownload: si llega menos de lo que dice su Content-Length.
    """
    with urllib.request.urlopen(f"{BASE_URL}/{key}", timeout=TIMEOUT_S) as resp:
        data = resp.read(MAX_DOWNLOAD_BYTES + 1)
        length = resp.headers.get("Content-Length")
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise ValueError(f"{key} is larger than {MAX_DOWNLOAD_BYTES:,} bytes; not reading it")
    if length is not None and length.isdigit() and len(data) < int(length):
        raise CutDownload(
            f"{key}: the download was cut at {len(data):,} of {int(length):,} bytes (the "
            "connection, not Binance); run it again"
        )
    return data


def size_of(key: str) -> int:
    """El tamaño en bytes de `key` en data.binance.vision, sin bajarlo (una petición HEAD).

    :raises ValueError: si la respuesta no dice su tamaño.
    """
    request = urllib.request.Request(f"{BASE_URL}/{key}", method="HEAD")
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as resp:
        length = resp.headers.get("Content-Length")
    if length is None or not length.isdigit():
        raise ValueError(f"{key}: data.binance.vision did not say its size ({length!r})")
    return int(length)


@dataclass(frozen=True)
class Republication:
    """Un zip guardado para el que Binance publica hoy otro CHECKSUM que el fijado al bajarlo."""

    key: str
    pinned: str  # sha256 fijado
    published: str  # sha256 que publica hoy
    kept: bool = True  # False: el zip guardado ya no está, solo su huella

    def __str__(self) -> str:
        gone = "" if self.kept else " (the stored zip is gone: only its pin is left)"
        return f"{self.key}: pinned sha256 {self.pinned}, published today {self.published}{gone}"


class Republished(Exception):
    """Binance ha vuelto a publicar zips ya guardados, y no hay lista donde apuntarlos.

    Lleva en `changes` el zip con que se paró. Se lanza en el primero si no hay lista donde
    apuntarlos, o si ya no queda el zip guardado que devolver (así que no se mira ninguno más):
    quien junta la lista no la tiene entera.
    """

    def __init__(self, changes: list[Republication]) -> None:
        super().__init__(f"Binance republished {len(changes)} stored zips: {changes[0]}")
        self.changes = changes


class PinMismatch(ValueError):
    """La huella de un zip en `data/raw` no es la del repo (`binance_state.Pins`)."""

    def __init__(self, key: str, message: str) -> None:
        super().__init__(message)
        self.key = key


def fetch(
    key: str,
    raw_dir: Path,
    republished: list[Republication] | None = None,
    pinned: str | None = None,
) -> bytes:
    """Devuelve el zip de `key`, comprobado contra su huella fija.

    La huella es el .CHECKSUM guardado junto al zip la primera vez que se bajó, y cada ejecución
    la compara con el que Binance publica hoy. Si son iguales, el zip
    guardado se reutiliza; si está dañado en el disco, se vuelve a bajar y tiene que dar el mismo
    sha256. Si Binance publica otro (ha republicado el archivo), no se baja ni se pisa nada: con
    `republished`, se apunta allí y se devuelve el zip guardado, comprobado con su huella, para
    que quien llama junte la lista entera antes de parar; sin él, o si del zip solo queda la
    huella, se para en el acto (`Republished`).

    :param republished: donde apuntar los zips republicados, o None para parar en el primero.
    :param pinned: la huella del repo (`binance_state.Pins`), si la tiene: manda sobre la de
        `raw_dir`, que tiene que ser igual, y si `raw_dir` ya no guarda ni la huella ni el zip, el
        que se baje tiene que dar esa.
    :raises Republished: si Binance ha republicado `key` y no hay `republished`, o no queda el
        zip guardado que devolver.
    :raises PinMismatch: si la huella de `raw_dir` no es `pinned`.
    :raises ValueError: si un zip, guardado o descargado, no coincide con su huella, hay un zip
        guardado sin huella, o `key` no vale (`check_key`).
    """
    check_key(key)
    path = raw_dir / key
    pin = pin_path(raw_dir, key)
    checksum = download(key + ".CHECKSUM").decode()
    published = sha256_of(checksum, f"the {key}.CHECKSUM Binance publishes today")
    local = sha256_of(pin.read_text(), f"the pin {pin}") if pin.exists() else None
    if local is None and path.exists():
        # Este código escribe la huella antes que el zip: un zip sin ella no sale de aquí.
        raise ValueError(
            f"{path} has no pinned {pin.name} next to it, so there is no telling what it should "
            "be; move it away and the next ingest downloads it again"
        )
    if pinned is not None and local is not None and local != pinned:
        raise PinMismatch(
            key,
            f"{key}: its pin in {raw_dir} is sha256 {local}, but the repo pins {pinned}; someone "
            "changed one of the two",
        )
    fixed = pinned or local
    if fixed is not None and published != fixed:
        return keep_republished(key, path, fixed, published, republished)
    if path.exists():
        data = path.read_bytes()
        try:
            verify(data, checksum)
            return data
        except ValueError:
            print(
                f"NOTE: {path} did not match its pinned sha256 (damaged on disk); downloading it "
                "again, it has to match the same one",
                file=sys.stderr,
            )
    data = download(key)
    try:
        verify(data, checksum)
    except ValueError as e:
        raise ValueError(f"{key}: {e}") from e
    path.parent.mkdir(parents=True, exist_ok=True)
    # Primero la huella: si el proceso muere entre medias, la siguiente ejecución baja el zip y
    # lo comprueba con ella.
    if not pin.exists():
        write_atomically(pin, checksum.encode())
    write_atomically(path, data)
    return data


def pin_path(raw_dir: Path, key: str) -> Path:
    """La huella de `key` en `raw_dir`: su .CHECKSUM, al lado del zip."""
    path = raw_dir / key
    return path.with_name(path.name + ".CHECKSUM")


@dataclass
class Cache:
    """Los zips de Binance de una ingesta: los de `raw_dir`, con las huellas del repo (`pins`).

    `fetch` apunta en `republished` los que Binance ha republicado (una vez cada uno) y, si el
    repo no tenía la huella de un zip (un mes o un día nuevos), se la añade. Una versión ya
    rechazada (`rejected`: clave y sha256) no se apunta: va a `still_rejected`, y se sigue con la
    guardada. `staged` son versiones nuevas en prueba (`republished`): con ellas `fetch` las
    devuelve en vez de las guardadas, sin mirar nada más.
    """

    raw_dir: Path
    pins: "Pins | None" = None
    rejected: set[tuple[str, str]] = field(default_factory=set)
    republished: list[Republication] = field(default_factory=list)
    still_rejected: list[Republication] = field(default_factory=list)
    staged: dict[str, bytes] = field(default_factory=dict)

    def fetch(self, key: str) -> bytes:
        """Devuelve el zip de `key` (`fetch`, con la huella del repo)."""
        if key in self.staged:
            return self.staged[key]
        pinned = self.pins.get(key) if self.pins is not None else None
        noted: list[Republication] = []
        data = fetch(key, self.raw_dir, noted, pinned)
        for change in noted:
            rejected = (change.key, change.published) in self.rejected
            seen = self.still_rejected if rejected else self.republished
            if change not in seen:
                seen.append(change)
        if self.pins is not None and pinned is None:
            pin = pin_path(self.raw_dir, key)
            self.pins.add(key, sha256_of(pin.read_text(), f"the pin {pin}"))
        return data


def keep_republished(
    key: str, path: Path, pinned: str, published: str, republished: list[Republication] | None
) -> bytes:
    """Apunta en `republished` un zip que Binance ha republicado y devuelve la copia guardada.

    :param pinned: el sha256 de su huella.
    :param published: el sha256 que Binance publica hoy.
    :raises Republished: si no hay `republished`, o ya no queda la copia guardada.
    :raises ValueError: si la copia guardada no coincide con su huella.
    """
    change = Republication(key, pinned, published, kept=path.exists())
    if republished is None or not change.kept:
        raise Republished([change])
    data = path.read_bytes()
    try:
        verify(data, pinned)
    except ValueError as e:
        raise ValueError(f"{key}, the stored copy: {e}") from e
    republished.append(change)
    return data


def write_atomically(path: Path, data: bytes) -> None:
    """Escribe `path` entero o nada: en `<nombre>.part` y luego un rename, con fsync.

    El fsync del `.part` y del directorio, como `catalog.replace_series`: sin ellos, un apagón
    tras el rename puede dejar una huella de 0 bytes.
    """
    part = path.with_name(path.name + ".part")
    part.write_bytes(data)
    fsync(part)
    part.rename(path)
    fsync(path.parent)


def zipped_csv(zip_bytes: bytes) -> tuple[str, str]:
    """Saca el nombre y el texto del único CSV de un zip de Binance, en memoria.

    :raises ValueError: si el zip no trae un solo archivo, o pasa de `MAX_CSV_BYTES` al abrirlo.
    """
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        name = only_member(zf)
        return name, zf.read(name).decode()


def only_member(zf: zipfile.ZipFile) -> str:
    """El nombre del único archivo de un zip de Binance, si no pasa de `MAX_CSV_BYTES` abierto.

    El tamaño lo declara el propio zip; si mintiera, zipfile para al leer más de lo declarado.

    :raises ValueError: si no trae un solo archivo, o es más grande.
    """
    infos = zf.infolist()
    if len(infos) != 1:
        raise ValueError(f"A Binance zip has one file; this one has {len(infos)}")
    if infos[0].file_size > MAX_CSV_BYTES:
        raise ValueError(
            f"{infos[0].filename!r} is {infos[0].file_size:,} bytes unzipped, more than "
            f"{MAX_CSV_BYTES:,}; not opening it"
        )
    return infos[0].filename


def has_header(text: str) -> bool:
    """Dice si un CSV de Binance trae fila de cabecera: los antiguos no la traen; los nuevos, sí."""
    return not text[:1].isdigit()


def parse_klines(zip_bytes: bytes, step: pd.Timedelta = ONE_MINUTE) -> pd.DataFrame:
    """Lee las velas de un zip, de 1m o de `step`, indexadas por hora de apertura (UTC).

    :raises ValueError: si open_time/close_time no siguen el patrón de velas de `step`.
    """
    name, text = zipped_csv(zip_bytes)
    df = pd.read_csv(
        io.StringIO(text),
        header=0 if has_header(text) else None,
        usecols=range(len(COLUMNS)),
        names=COLUMNS,
    )
    # Convención de Binance: open_time es el inicio y close_time = open_time + step - 1 ms (en
    # 1m, 59 999). Solo se usa open_time; el marcado al cierre se hace en bars.candles_to_bars.
    ms = int(step / pd.Timedelta("1ms"))
    if not ((df.open_time % ms == 0) & (df.close_time == df.open_time + ms - 1)).all():
        raise ValueError(f"{name!r}: open_time/close_time are not those of {ms:,} ms candles")
    df.index = pd.to_datetime(df.pop("open_time"), unit="ms", utc=True)
    df.index.name = "open_time"
    return df.drop(columns="close_time")


def parse_funding(zip_bytes: bytes) -> pd.DataFrame:
    """Lee los pagos de funding de un zip: `rate` e `interval_h`, indexados por hora de pago.

    :raises ValueError: si las columnas no son las esperadas.
    """
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        name = only_member(zf)
        df = pd.read_csv(zf.open(name))
    if list(df.columns) != ["calc_time", "funding_interval_hours", "last_funding_rate"]:
        raise ValueError(f"{name!r}: unexpected columns {list(df.columns)}")
    df.index = pd.to_datetime(df.pop("calc_time"), unit="ms", utc=True)
    return df.rename(columns={"funding_interval_hours": "interval_h", "last_funding_rate": "rate"})


def funding_updates(symbol: str, cache: Cache, inst: CryptoPerpetual) -> list[FundingRateUpdate]:
    """Descarga toda la historia de funding del perpetuo, con su huella como las velas (`fetch`)."""
    keys = list_keys(FUNDING_PREFIX.format(symbol=symbol))
    df = pd.concat([parse_funding(cache.fetch(key)) for key in keys]).sort_index()
    df = df[~df.index.duplicated(keep="last")]
    return [
        FundingRateUpdate(
            instrument_id=inst.id,
            rate=Decimal(repr(rate)),
            interval=int(interval_h) * 60,
            ts_event=ts,
            ts_init=ts,
        )
        for ts, rate, interval_h in zip(
            df.index.as_unit("ns").asi8.tolist(), df.rate, df.interval_h, strict=True
        )
    ]


def load_1m(
    symbol: str, keys: list[str], cache: Cache, repairs: dict[str, str]
) -> tuple[pd.DataFrame, list[str]]:
    """Reúne toda la historia de velas de 1m de `symbol`, sin minutos repetidos y rehecha.

    :param keys: los zips de 1m que leer (`available_zips`).
    :param repairs: los días que rehacer, como en `repair`.
    :returns: las velas, y una línea por día rehecho (`repair`).
    """
    frames = [parse_klines(cache.fetch(key)) for key in keys]
    df = pd.concat(frames).sort_index()
    return repair(df[~df.index.duplicated(keep="last")], symbol, cache, repairs)


def trades_to_1m(zip_bytes: bytes, day: pd.Timestamp, prev_close: float) -> pd.DataFrame:
    """Agrega las operaciones de un zip diario de trades en las 1440 velas de 1m de `day`.

    Como las velas de Binance: cada operación va al minuto de su `time` y, dentro de él, en el
    orden de su `id`; apertura, la primera; cierre, la última; volumen, la suma exacta de las
    cantidades. Un minuto sin operaciones queda plano al cierre anterior y con volumen 0 (una
    parada); `prev_close` es el cierre del minuto anterior a `day`. Comprobado el 2026-11-23: en
    los minutos buenos de los días rehechos da exactamente las velas del archivo de Binance
    (también su número de operaciones).

    :raises ValueError: si algún `id` se repite, alguna operación cae fuera de `day` o tiene una
        cantidad que no es de milésimas (el lote de los dos pares).
    """
    name, text = zipped_csv(zip_bytes)
    trades = pd.read_csv(
        io.StringIO(text),
        header=0 if has_header(text) else None,
        names=TRADE_COLUMNS,
        usecols=["id", "price", "qty", "time"],
    ).sort_values("id", kind="stable")
    # Una operación repetida sumaría volumen de más, y check_repair solo para lo que falta.
    if trades.id.duplicated().any():
        raise ValueError(f"{name!r}: a trade id appears more than once")
    minutes = pd.date_range(day, periods=24 * 60, freq="1min", name="open_time")
    trades.index = pd.to_datetime(trades.pop("time") // 60_000 * 60_000, unit="ms", utc=True)
    if not trades.index.isin(minutes).all():
        raise ValueError(f"{name!r}: there are trades outside {day:%Y-%m-%d}")
    # En enteros de milésimas: sumar millones de floats arrastraría error.
    milli = (trades.qty * 1000).round()
    if ((trades.qty * 1000 - milli).abs() > 1e-6).any():
        raise ValueError(f"{name!r}: a trade quantity is not a whole number of 0.001")
    price = trades.price.groupby(level=0)
    candles = pd.DataFrame(
        {
            "open": price.first(),
            "high": price.max(),
            "low": price.min(),
            "close": price.last(),
            "volume": milli.astype("int64").groupby(level=0).sum() / 1000,
        }
    ).reindex(minutes)
    quiet = candles.volume.isna()
    last_close = candles.close.ffill().fillna(prev_close)
    for column in ("open", "high", "low", "close"):
        candles.loc[quiet, column] = last_close[quiet]
    candles.loc[quiet, "volume"] = 0.0
    return candles


def repair(
    candles: pd.DataFrame, symbol: str, cache: Cache, repairs: dict[str, str]
) -> tuple[pd.DataFrame, list[str]]:
    """Rehace los días `repairs` de `symbol` con su archivo diario, comprobado con su CHECKSUM.

    Las velas de cada día se sustituyen enteras por las del diario de velas o por las de sus
    operaciones (`trades_to_1m`), tras `check_repair`.

    :param candles: toda la historia de 1m de `symbol`, sin minutos repetidos.
    :param repairs: día ("2025-01-14") -> "klines" o "trades" (`binance_state.State.repairs_of`).
    :returns: las velas rehechas, y una línea por día con cuántos minutos cambian y su volumen.
    """
    out = candles.copy()
    notes = []
    for day_text, source in sorted(repairs.items()):  # en orden: ver `before`
        day = pd.Timestamp(day_text, tz="UTC")
        old = candles[(candles.index >= day) & (candles.index < day + pd.Timedelta("1D"))]
        data = cache.fetch(DAILY_KEYS[source].format(symbol=symbol, day=day_text))
        if source == "klines":
            new = parse_klines(data)
        else:
            # De `out`: si la víspera también se rehízo, su cierre bueno es el de `out`.
            before = out.close[out.index < day]
            new = trades_to_1m(data, day, float(before.iloc[-1]) if len(before) else float("nan"))
        changed = check_repair(old, new, f"{symbol} {day_text}")
        out.loc[new.index, OHLCV] = new[OHLCV].to_numpy()
        notes.append(
            f"{day_text} rebuilt from the daily {source} file: {changed} minutes changed, "
            f"volume {old.volume.sum():,.3f} -> {new.volume.sum():,.3f}"
        )
    return out, notes


def check_repair(old: pd.DataFrame, new: pd.DataFrame, what: str) -> int:
    """Comprueba que las velas `new` de un día solo añaden lo que les falta a las `old`.

    Un archivo diario se usa porque al mensual le faltan operaciones, así que ningún minuto puede
    quedarse con menos volumen; uno con el mismo volumen, si lo hubo, tiene que ser idéntico, y uno
    sin volumen, plano. Para si no es así: el diario no sería mejor, o Binance ha cambiado algo.

    :param what: el símbolo y el día, para el mensaje.
    :returns: cuántos minutos cambian.
    :raises ValueError: si `new` no son los mismos minutos o quitaría algo de `old`.
    """
    if not new.index.equals(old.index) or len(new) != 24 * 60 or new[OHLCV].isna().any(axis=None):
        raise ValueError(f"{what}: the daily file does not have the same 1440 minutes")
    differ = (new[OHLCV] != old[OHLCV]).any(axis=1)
    volume, old_volume = new.volume.round(6), old.volume.round(6)
    for problem, minutes in (
        ("less volume than the monthly one", volume < old_volume),
        (
            "the volume of the monthly one but other prices",
            differ & (volume == old_volume) & (old_volume > 0),
        ),
        ("no volume and a price that moves", (volume == 0) & (new[OHLCV[:4]].nunique(axis=1) > 1)),
    ):
        if minutes.any():
            raise ValueError(
                f"{what}: the daily file has {problem} in {int(minutes.sum())} minutes, the first "
                f"opening {minutes.idxmax():%H:%M}; it would not repair the day"
            )
    return int(differ.sum())
