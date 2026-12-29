"""Graba las velas de BTC de la API pública de Hyperliquid antes de que salgan de su ventana.

    python3 -I hl_recorder.py [--dir DIR]

Corre en el servidor con el Python del sistema, solo con la biblioteca estándar: nada que vetar
ni que actualizar. La API solo sirve las 5000 últimas velas de cada intervalo (en 1m, unos 3,5
días), así que lo que no se graba a tiempo se pierde.

Cada ejecución pide, por intervalo, desde la última vela grabada (con un solape) hasta ahora, y
guarda la respuesta tal cual, comprimida, en `DIR/candles/<intervalo>/<fin>.json.gz`, donde `<fin>`
es el `endTime` pedido (UTC, `AAAAMMDDTHHMMSSZ`). Sin nada grabado, o si lo último no se puede
leer, pide la ventana entera. Nunca sobrescribe un archivo: escribe en `DIR/tmp/` y lo enlaza en su
sitio con `link`, que falla si ya existe.

Al acabar, si `$HL_RECORDER_HEALTHCHECK_URL` tiene la URL de un check de Healthchecks.io, le avisa
de cómo fue (sin ella, graba igual). `DIR` es `--dir` o, bajo systemd, su `StateDirectory`
(`$STATE_DIRECTORY`). Códigos de salida:
0 si se grabó todo; 1 si algún intervalo no se pudo grabar (el motivo, en stderr); 2 si la
invocación o el directorio no sirven. Detalles: docs/servidor.md.
"""

import argparse
import gzip
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

COIN = "BTC"
INFO_URL = "https://api.hyperliquid.xyz/info"
# Minutos de cada intervalo, en el orden en que se piden. Solo los que la API pierde en menos de
# dos meses: de 30m da 104 días, de 1h unos 208, de 4h unos 2,3 años y de 1d
# toda la historia. Y, hasta 15m, una vela deja de regrabarse a las 15 h (el solape).
INTERVALS = {"1m": 1, "5m": 5, "15m": 15}
# Velas que se vuelven a pedir antes de la última grabada: la que estaba abierta, y alguna cerrada
# que Hyperliquid corrija después (se ha visto con el volumen). 60 cuestan 1 de peso más.
OVERLAP_CANDLES = 60
# Sin límite, una conexión colgada dejaría la ejecución esperando para siempre.
TIMEOUT_S = 30
# La ventana entera de 1m ocupa unos 700 kB: una respuesta mucho mayor no es de velas.
MAX_RESPONSE_BYTES = 8_000_000
ATTEMPTS = 3
RETRY_WAIT_S = 20
PAUSE_S = 1  # entre peticiones, para no apurar el presupuesto de peso por IP
# Pasado este plazo no se empieza otro intervalo. El peor caso de uno (3 timeouts de 30 s y las
# esperas de 20 y 40 s) son 150 s, así que una ejecución acaba en menos de 15 min, dentro del
# TimeoutStartSec=20min de la unidad, que solo corta si algo se cuelga de otra forma.
DEADLINE_S = 12 * 60
# Por debajo de esto no se escribe: el disco es de todo el servidor.
MIN_FREE_BYTES = 200_000_000
# El nombre de cada archivo es la hora del servidor y el PC decide con ella qué velas estaban
# cerradas: con el reloj desviado más que esto respecto al `Date` de la API, no se graba.
MAX_CLOCK_SKEW_S = 60
NAME_FORMAT = "%Y%m%dT%H%M%SZ"
# Healthchecks.io: al acabar se avisa a su URL (bien) o a <URL>/fail (mal); si deja de recibir
# avisos, o recibe un fail, avisa a Cayi. La URL, un secreto ligero, llega por el entorno
# (EnvironmentFile en la unidad; docs/servidor.md). Solo se acepta hc-ping.com: nada de mandar
# avisos a otro sitio por una variable mal puesta.
HEALTHCHECK_ENV = "HL_RECORDER_HEALTHCHECK_URL"
HEALTHCHECK_URL = re.compile(r"https://hc-ping\.com/[A-Za-z0-9_-]+(/[a-z0-9_-]+)?")
PING_TIMEOUT_S = 10

Post = Callable[[dict], bytes]


class RecordError(Exception):
    """Un intervalo que no se pudo grabar, con el motivo."""


def post(payload: dict) -> bytes:
    """Hace un POST a la API `info` y devuelve el cuerpo de la respuesta tal cual."""
    req = urllib.request.Request(
        INFO_URL, json.dumps(payload).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        body = resp.read(MAX_RESPONSE_BYTES + 1)
        date = resp.headers.get("Date")
    if len(body) > MAX_RESPONSE_BYTES:
        raise RecordError(f"response larger than {MAX_RESPONSE_BYTES} bytes")
    check_clock(date, time.time())
    return body


def check_clock(date: str | None, now_s: float) -> None:
    """Comprueba que el reloj local (`now_s`) no se aparta del `Date` de la respuesta.

    Sin `Date`, o si no se entiende, no se puede comprobar y se graba igual.

    :raises RecordError: si se aparta más de `MAX_CLOCK_SKEW_S`.
    """
    try:
        server_s = parsedate_to_datetime(date).timestamp() if date else None
    except (TypeError, ValueError):
        server_s = None
    if server_s is not None and abs(now_s - server_s) > MAX_CLOCK_SKEW_S:
        raise RecordError(
            f"local clock is {now_s - server_s:+.0f} s off the API's Date ({date}); not recording"
        )


def fetch(payload: dict, post: Post = post, sleep: Callable[[float], None] = time.sleep) -> bytes:
    """Pide `payload`, con hasta `ATTEMPTS` intentos si falla la red, el servidor o da 429.

    Un error 4xx distinto de 429 no se reintenta: la petición está mal y repetirla no lo arregla.
    """
    error = ""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return post(payload)
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise RecordError(f"HTTP {e.code} {e.reason}") from e
            error = f"HTTP {e.code} {e.reason}"
        except (urllib.error.URLError, OSError) as e:  # TimeoutError es un OSError
            error = f"{type(e).__name__}: {e}"
        if attempt < ATTEMPTS:
            print(f"  attempt {attempt} failed ({error}), retrying", file=sys.stderr)
            sleep(RETRY_WAIT_S * attempt)
    raise RecordError(f"{ATTEMPTS} attempts failed, the last with {error}")


def check_candles(body: bytes, interval: str, end_ms: int) -> list[dict]:
    """Comprueba que `body` es una lista no vacía de velas de BTC en `interval` y la devuelve.

    Ninguna puede abrir después de `end_ms`, el `endTime` pedido: el PC la rechazaría.

    :raises RecordError: si no lo es; una respuesta así no se guarda.
    """
    try:
        candles = json.loads(body)
    except ValueError as e:
        raise RecordError(f"response is not JSON: {body[:200]!r}") from e
    if not isinstance(candles, list) or not candles:
        raise RecordError(f"expected a non-empty list of candles, got {body[:200]!r}")
    for c in candles:
        if not (
            isinstance(c, dict)
            and isinstance(c.get("t"), int)
            and c["t"] <= end_ms
            and c.get("s") == COIN
            and c.get("i") == interval
        ):
            raise RecordError(f"not a {COIN} {interval} candle opening by {end_ms}: {c!r:.200}")
    return candles


def last_open_ms(series_dir: Path) -> int | None:
    """Devuelve la apertura (ms Unix) de la última vela del archivo más reciente de `series_dir`.

    None si no hay ninguno o no se puede leer: entonces se pide la ventana entera, que es lo
    seguro.
    """
    files = sorted(series_dir.glob("*.json.gz"))
    if not files:
        return None
    try:
        candles = json.loads(gzip.decompress(files[-1].read_bytes()))
        return max(c["t"] for c in candles)
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"  cannot read {files[-1]} ({e}), asking for the whole window", file=sys.stderr)
        return None


def save(body: bytes, target: Path, tmp_dir: Path) -> None:
    """Guarda `body` comprimido en `target` sin sobrescribir nunca, a prueba de cortes.

    Escribe en `tmp_dir` (el mismo sistema de archivos), hace fsync y lo enlaza en `target`:
    `os.link` falla si `target` existe, mientras que un rename lo pisaría.

    :raises RecordError: si `target` ya existe.
    """
    tmp = tmp_dir / f"{target.parent.name}-{target.name}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(gzip.compress(body, mtime=0))
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, target)
        except FileExistsError:
            raise RecordError(f"{target} already exists; it is never overwritten") from None
    finally:
        tmp.unlink(missing_ok=True)
    fsync_dir(target.parent)


def fsync_dir(path: Path) -> None:
    """Fuerza a disco las entradas de un directorio: un enlace nuevo solo no aguanta un apagón."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def record_interval(root: Path, interval: str, end_s: int, post: Post) -> str:
    """Pide y guarda las velas de `interval` hasta `end_s` (s Unix); devuelve un resumen.

    :raises RecordError: si no se pudo grabar.
    """
    series_dir = root / "candles" / interval
    series_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    last = last_open_ms(series_dir)
    end_ms, overlap_ms = end_s * 1000, OVERLAP_CANDLES * INTERVALS[interval] * 60_000
    # Acotado por `end_ms`: una última vela en el futuro (el reloj iba adelantado) no deja pedir un
    # tramo vacío para siempre.
    start_ms = 0 if last is None else max(0, min(last, end_ms) - overlap_ms)
    payload = {
        "type": "candleSnapshot",
        "req": {"coin": COIN, "interval": interval, "startTime": start_ms, "endTime": end_ms},
    }
    body = fetch(payload, post)
    candles = check_candles(body, interval, end_ms)
    name = datetime.fromtimestamp(end_s, UTC).strftime(NAME_FORMAT) + ".json.gz"
    target = series_dir / name
    save(body, target, root / "tmp")
    first, final = (
        datetime.fromtimestamp(t / 1000, UTC).strftime("%Y-%m-%d %H:%M")
        for t in (candles[0]["t"], candles[-1]["t"])
    )
    since = "the whole window" if last is None else "since the last recorded"
    return f"{len(candles)} candles {first} -> {final} ({since}), {target.stat().st_size} bytes"


def record(root: Path, now_s: int | None = None, post: Post = post) -> int:
    """Graba todos los intervalos en `root`; devuelve el código de salida (0, o 1 si falló alguno).

    Un intervalo que falla no impide grabar los demás; pasado `DEADLINE_S`, los que faltan se dan
    por no grabados.
    """
    started = time.monotonic()
    end_s = int(time.time()) if now_s is None else now_s
    tmp_dir = root / "tmp"
    # Lo que quede de una ejecución cortada: el archivo bueno, si llegó, ya está enlazado.
    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(mode=0o755)
    failed: list[str] = []
    for i, interval in enumerate(INTERVALS):
        if i:
            time.sleep(PAUSE_S)
        try:
            if time.monotonic() - started > DEADLINE_S:
                raise RecordError(f"out of time ({DEADLINE_S} s), not started")
            free = shutil.disk_usage(root).free
            if free < MIN_FREE_BYTES:
                raise RecordError(f"only {free} bytes free, below {MIN_FREE_BYTES}")
            print(f"{interval}: {record_interval(root, interval, end_s, post)}", flush=True)
        except (RecordError, OSError) as e:
            print(f"{interval}: NOT RECORDED: {e}", file=sys.stderr, flush=True)
            failed.append(interval)
    if failed:
        print(f"not recorded: {', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


def ping(url: str | None, status: int) -> None:
    """Avisa a Healthchecks.io de cómo acabó la ejecución: `url` si `status` es 0, si no `/fail`.

    Sin `url` no hace nada. Un fallo del aviso solo se anota: nunca hace fallar la grabación. La
    URL no se imprime nunca (quien la tenga puede avisar en nombre del grabador).
    """
    if not url:
        return
    if not HEALTHCHECK_URL.fullmatch(url):
        print(
            f"healthcheck: ${HEALTHCHECK_ENV} is not an hc-ping.com URL; not pinging",
            file=sys.stderr,
        )
        return
    target = url if status == 0 else f"{url}/fail"
    req = urllib.request.Request(target, f"exit status {status}\n".encode(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=PING_TIMEOUT_S) as resp:
            resp.read(100)
    # Cualquier error, también uno inesperado: la grabación ya está hecha y no depende del aviso.
    except Exception as e:
        print(f"healthcheck: ping failed ({type(e).__name__})", file=sys.stderr)


def main() -> int:
    """Lee los argumentos, comprueba el directorio, graba y avisa a Healthchecks.io."""
    status = run()
    ping(os.environ.get(HEALTHCHECK_ENV), status)
    return status


def run() -> int:
    """Lee los argumentos, comprueba el directorio y graba; devuelve el código de salida."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument(
        "--dir",
        type=Path,
        default=os.environ.get("STATE_DIRECTORY"),
        help="dónde grabar (por defecto, $STATE_DIRECTORY de systemd)",
    )
    args = parser.parse_args()
    if args.dir is None:
        print("hl-recorder: pass --dir or run it under systemd", file=sys.stderr)
        return 2
    root: Path = args.dir
    try:
        usable = root.is_dir() and os.access(root, os.W_OK)
    except OSError:  # p. ej. sin permiso para atravesar un directorio de la ruta
        usable = False
    if not usable:
        print(f"hl-recorder: {root} is not a writable directory", file=sys.stderr)
        return 2
    return record(root)


if __name__ == "__main__":
    sys.exit(main())
