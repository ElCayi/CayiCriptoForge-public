"""Graba el mark, el oráculo y los demás precios de BTC de Hyperliquid tal como se publican.

    python3 -I hl_mark_recorder.py [--dir DIR] [--seal]

Corre en el servidor como servicio continuo (`hl-mark-recorder.service`), con el Python del sistema
y solo la biblioteca estándar, como el grabador de velas. El mark no tiene historia gratuita: lo
que no se graba al publicarse se pierde (docs/servidor.md).

Una conexión websocket a `activeAssetCtx` de BTC, que manda un mensaje por segundo. De cada uno
guarda solo los precios (mark, oráculo, mid, impact prices, premium y funding previsto, con sus
textos tal cual) y la hora de llegada en ms, una línea JSON por mensaje, más líneas de evento
(`start`, `connect`, `subscribed`, `disconnect`, `clock`, `hour`, `stop`…). Escribe la hora en
curso, sin comprimir y con flush por línea, en `DIR/marks-tmp/` (que el grabador de velas no
toca), y al acabar cada hora la sella comprimida en `DIR/marks/<primera>_<última>.jsonl.gz`, con
las horas de llegada de su primera y su última línea. Nunca sobrescribe: enlaza con `link`. Al
arrancar sella lo que dejó un proceso cortado, sin la línea final rota.

Cada hora apunta su cobertura (qué parte de la hora tuvo el mark seguido, con el reloj
comprobado) en el archivo sellado y en el journal, con el desvío del reloj y la ida y vuelta de
`exchangeStatus`. Si la cobertura llega al `MIN_COVERAGE`, avisa al check de Healthchecks.io de
`$HL_MARK_RECORDER_HEALTHCHECK_URL`. `DIR` es `--dir` o, bajo systemd, su `StateDirectory`.
Habla con systemd por `$NOTIFY_SOCKET` (listo y watchdog). Sale con 0 al pararlo (SIGTERM) y con
2 si el directorio no sirve. Con `--seal`, solo sella lo que dejó un proceso cortado y sale: lo
usa uninstall.sh, con el grabador parado, para que `marks-tmp/` no se quede con una hora que el
PC no puede traer.
"""

import argparse
import base64
import filecmp
import gzip
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import BinaryIO

HOST = "api.hyperliquid.xyz"
WS_PATH = "/ws"
INFO_URL = f"https://{HOST}/info"
COIN = "BTC"
SUBSCRIBE = {"method": "subscribe", "subscription": {"type": "activeAssetCtx", "coin": COIN}}
# Los precios del `ctx` que se guardan, con su nombre en cada línea. Volumen y
# open interest cambian cada segundo y no sirven para precios: no se guardan.
FIELDS = {
    "markPx": "mark",
    "oraclePx": "oracle",
    "midPx": "mid",
    "premium": "premium",
    "funding": "funding",
}
MAX_FIELD_CHARS = 40

# El cliente websocket (RFC 6455), lo justo para un servidor y un canal, con topes antes de leer.
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
# Los tipos de trama; los de control (cierre, ping y pong) son del 8 en adelante.
CONTINUATION, TEXT, BINARY, CLOSE, PING, PONG = 0, 1, 2, 8, 9, 10
MAX_HEADER_BYTES = 8192
# Un mensaje de `activeAssetCtx` ocupa unos 320 bytes.
MAX_MESSAGE_BYTES = 65536
# Todo lo que cuesta abrir la conexión (TCP, TLS y handshake) cabe en esto, lejos del watchdog de
# 60 s; cada dirección de la API, como mucho `ADDRESS_TIMEOUT_S`, para que una que no responde (un
# IPv6 sin ruta) no impida probar las demás.
CONNECT_TIMEOUT_S = 20
ADDRESS_TIMEOUT_S = 5
RECV_BYTES = 16384
TICK_S = 1.0  # cada cuánto se atiende lo demás (watchdog, horas, reloj) aunque no llegue nada
# El canal manda cada ~1 s (el mayor hueco medido, 2,16 s): tanto silencio es una conexión muerta.
SILENCE_S = 10
# Hyperliquid cierra la conexión si el cliente no le manda nada en 60 s.
PING_EVERY_S = 30
# Esperas entre reconexiones; Hyperliquid admite 30 conexiones nuevas por minuto y por IP.
BACKOFF_S = (2, 4, 8, 16, 32, 60)
LONG_LIVED_S = 60  # una conexión que duró esto vuelve a la primera espera

# El reloj, contra `exchangeStatus` (peso 2): la hora de cada línea es la de llegada y decide en qué
# minuto cae cada mark.
CLOCK_EVERY_S = 600
CLOCK_TOLERANCE_MS = 1000
# Sin una comprobación buena en este tiempo (dos fallidas seguidas), la cobertura deja de contar.
CLOCK_VALID_MS = 1_500_000
HTTP_TIMEOUT_S = 10

# Un tramo cuenta como cubierto si dos mensajes seguidos de la misma conexión llegan a menos de
# esto. Lo mismo aplicará el PC (docs/servidor.md).
MAX_GAP_MS = 5000
HOUR_MS = 3_600_000
MIN_FREE_BYTES = 200_000_000  # como el grabador de velas: el disco es pequeño y compartido
DISK_EVERY_S = 60
# Una hora normal ocupa unos 650 kB sin comprimir: mucho más es un servidor que manda de más.
MAX_SEGMENT_BYTES = 32_000_000
NAME_FORMAT = "%Y%m%dT%H%M%S"
WATCHDOG_EVERY_S = 10  # WatchdogSec=60 en la unidad

HEALTHCHECK_ENV = "HL_MARK_RECORDER_HEALTHCHECK_URL"
HEALTHCHECK_URL = re.compile(r"https://hc-ping\.com/[A-Za-z0-9_-]+(/[a-z0-9_-]+)?")
# Cayi, nov-2026: el check pasa a verde con cada hora que llega a esto; con menos, se calla y
# Healthchecks.io avisa al pasar el periodo y la gracia.
MIN_COVERAGE = 0.90

Line = dict  # una línea del archivo: siempre con "t" (ms Unix de llegada)


class ProtocolError(Exception):
    """El servidor habló algo que no es el websocket que esperamos."""


class Closed(Exception):
    """El servidor cerró la conexión."""


def ms(t: float) -> int:
    """Pasa segundos Unix a milisegundos enteros."""
    return round(t * 1000)


def stamp(t_ms: int) -> str:
    """Escribe una hora en ms como en los nombres de archivo: `20261115T150000.123Z`."""
    return datetime.fromtimestamp(t_ms // 1000, UTC).strftime(NAME_FORMAT) + f".{t_ms % 1000:03d}Z"


def log(text: str) -> None:
    """Escribe una línea en el journal."""
    print(text, flush=True)


def in_background(job: Callable[[], None]) -> None:
    """Lanza `job` en un hilo aparte: una petición HTTP no puede retrasar la hora de llegada."""
    threading.Thread(target=job, daemon=True).start()


def error_text(e: BaseException, context: str = "") -> str:
    """Resume un error para una línea o el journal: `context`, su tipo y su mensaje (200 chars)."""
    return f"{context}{type(e).__name__}: {e}"[:200]


# --- El cliente websocket ---------------------------------------------------------------------


def accept_for(key: str) -> str:
    """Devuelve el `Sec-WebSocket-Accept` que un servidor honrado responde a `key`."""
    return base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()


def handshake_request(key: str) -> bytes:
    """Construye la petición HTTP que abre el websocket."""
    return (
        f"GET {WS_PATH} HTTP/1.1\r\nHost: {HOST}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    ).encode()


def read_handshake(sock: socket.socket, deadline: float) -> tuple[bytes, bytes]:
    """Lee la cabecera de la respuesta, con tope de tamaño y de tiempo; devuelve (cabecera, resto).

    El resto son bytes que ya pertenecen a las primeras tramas.

    :raises ProtocolError: si pasa de `MAX_HEADER_BYTES` o de `deadline` (s, `time.monotonic`).
    """
    buf = b""
    while b"\r\n\r\n" not in buf:
        if len(buf) > MAX_HEADER_BYTES:
            raise ProtocolError(f"handshake header longer than {MAX_HEADER_BYTES} bytes")
        left = deadline - time.monotonic()
        if left <= 0:
            raise ProtocolError("handshake too slow")
        sock.settimeout(left)
        chunk = sock.recv(MAX_HEADER_BYTES + 4 - len(buf))
        if not chunk:
            raise Closed("closed during the handshake")
        buf += chunk
    head, rest = buf.split(b"\r\n\r\n", 1)
    if len(head) > MAX_HEADER_BYTES:
        raise ProtocolError(f"handshake header longer than {MAX_HEADER_BYTES} bytes")
    return head, rest


def check_handshake(head: bytes, key: str) -> None:
    """Comprueba que la cabecera acepta el websocket pedido con `key`, sin extensiones.

    :raises ProtocolError: si no.
    """
    status, *lines = head.decode("latin-1").split("\r\n")
    if not re.fullmatch(r"HTTP/1\.1 101( .*)?", status):
        raise ProtocolError(f"expected 101, got {status[:100]!r}")
    headers: dict[str, str] = {}
    for line in lines:
        name, sep, value = line.partition(":")
        if not sep:
            raise ProtocolError(f"bad header line {line[:100]!r}")
        headers[name.strip().lower()] = value.strip()
    if headers.get("upgrade", "").lower() != "websocket":
        raise ProtocolError("no Upgrade: websocket")
    if "upgrade" not in (t.strip().lower() for t in headers.get("connection", "").split(",")):
        raise ProtocolError("no Connection: Upgrade")
    if headers.get("sec-websocket-accept") != accept_for(key):
        raise ProtocolError("wrong Sec-WebSocket-Accept")
    # No se pidió ninguna: una extensión cambiaría el significado de los bits RSV.
    if "sec-websocket-extensions" in headers or "sec-websocket-protocol" in headers:
        raise ProtocolError("the server chose an extension or subprotocol we did not ask for")


def client_frame(opcode: int, payload: bytes) -> bytes:
    """Construye una trama de cliente, enmascarada como exige el protocolo."""
    n = len(payload)
    if n < 126:
        head = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
    else:
        head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
    mask = os.urandom(4)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


class FrameParser:
    """Junta las tramas del servidor en mensajes y rechaza lo que el protocolo no permite.

    Se le dan bytes según llegan (`feed`), así que un timeout a mitad de trama no pierde nada.
    Nunca guarda más de una trama a medias: la longitud se comprueba antes de leer su cuerpo.
    """

    def __init__(self) -> None:
        self.buf = bytearray()
        self.parts: list[bytes] | None = None  # el mensaje fragmentado en curso
        self.opcode = 0
        self.size = 0
        self.error: ProtocolError | None = None  # tras mensajes buenos del mismo trozo

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        """Añade `data` y devuelve los mensajes completos, (opcode, cuerpo), en orden.

        Los de control (ping, pong, close) salen solos, también entre los fragmentos de otro. Si
        una trama mala llega tras mensajes buenos del mismo trozo, devuelve esos y el error sale
        en la siguiente llamada: no se pierden.

        :raises ProtocolError: ante una trama que el protocolo no permite o un mensaje demasiado
            grande.
        """
        if self.error is not None:
            raise self.error
        self.buf += data
        out: list[tuple[int, bytes]] = []
        try:
            self._parse(out)
        except ProtocolError as e:
            if not out:
                raise
            self.error = e
        return out

    def _parse(self, out: list[tuple[int, bytes]]) -> None:
        """Pasa a `out` los mensajes completos del búfer."""
        while (frame := self._frame()) is not None:
            fin, opcode, payload = frame
            if opcode >= CLOSE:
                out.append((opcode, payload))
                continue
            if opcode == CONTINUATION:
                if self.parts is None:
                    raise ProtocolError("continuation frame without a message to continue")
            elif self.parts is not None:
                raise ProtocolError("a new message started inside a fragmented one")
            else:
                self.parts, self.opcode, self.size = [], opcode, 0
            self.parts.append(payload)
            self.size += len(payload)
            if fin:
                out.append((self.opcode, b"".join(self.parts)))
                self.parts = None

    def _frame(self) -> tuple[bool, int, bytes] | None:
        """Saca la siguiente trama completa del búfer, o None si aún no ha llegado entera."""
        buf = self.buf
        if len(buf) < 2:
            return None
        b0, b1 = buf[0], buf[1]
        fin, opcode, n = bool(b0 & 0x80), b0 & 0x0F, b1 & 0x7F
        if b0 & 0x70:
            raise ProtocolError("RSV bits set without an extension")
        if b1 & 0x80:
            raise ProtocolError("masked frame from the server")
        if opcode not in (CONTINUATION, TEXT, BINARY, CLOSE, PING, PONG):
            raise ProtocolError(f"unknown opcode {opcode}")
        if opcode >= CLOSE and (n > 125 or not fin):
            raise ProtocolError("control frame longer than 125 bytes or fragmented")
        head = 2
        if n == 126:
            if len(buf) < 4:
                return None
            (n,) = struct.unpack_from("!H", buf, 2)
            head = 4
        elif n == 127:
            if len(buf) < 10:
                return None
            (n,) = struct.unpack_from("!Q", buf, 2)
            head = 10
        so_far = self.size if opcode == CONTINUATION else 0
        if so_far + n > MAX_MESSAGE_BYTES:
            raise ProtocolError(f"message longer than {MAX_MESSAGE_BYTES} bytes")
        if len(buf) < head + n:
            return None
        payload = bytes(buf[head : head + n])
        del buf[: head + n]
        return fin, opcode, payload


class Connection:
    """Una conexión websocket abierta: manda texto, recibe mensajes y responde a los pings."""

    def __init__(self, sock: socket.socket, rest: bytes = b"") -> None:
        self.sock = sock
        self.parser = FrameParser()
        self.pending = self.parser.feed(rest)
        self.failure: Exception | None = None  # el cierre tras textos que ya se devolvieron

    def send_text(self, obj: object) -> None:
        """Manda `obj` como mensaje de texto JSON."""
        self.sock.sendall(client_frame(TEXT, json.dumps(obj).encode()))

    def receive(self) -> list[bytes]:
        """Espera hasta `TICK_S` y devuelve los mensajes de texto que hayan llegado (o ninguno).

        Contesta los pings y deja fuera los pongs. Si tras unos textos llega un cierre o algo que
        no es texto, devuelve esos textos y lanza el error en la siguiente llamada.

        :raises Closed: si el servidor cerró la conexión.
        :raises ProtocolError: si mandó algo que no es websocket o no es texto.
        """
        if self.failure is not None:
            raise self.failure
        if self.parser.error is not None and not self.pending:
            raise self.parser.error
        messages, self.pending = self.pending, []
        if not messages:
            try:
                data = self.sock.recv(RECV_BYTES)
            except TimeoutError:
                return []
            if not data:
                raise Closed("connection closed without a close frame")
            messages = self.parser.feed(data)
        texts = []
        for opcode, payload in messages:
            if opcode == PING:
                self.sock.sendall(client_frame(PONG, payload))
            elif opcode == TEXT:
                texts.append(payload)
            elif opcode in (CLOSE, BINARY):
                if opcode == CLOSE:
                    code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else None
                    failure: Exception = Closed(f"close frame from the server (code {code})")
                else:
                    failure = ProtocolError("binary message; only text is expected")
                if not texts:
                    raise failure
                self.failure = failure
                break
        return texts

    def close(self) -> None:
        """Manda el cierre si puede y cierra el socket."""
        try:
            self.sock.settimeout(1)
            self.sock.sendall(client_frame(CLOSE, struct.pack("!H", 1000)))
        except OSError:
            pass
        self.sock.close()


def connect_tcp(deadline: float) -> socket.socket:
    """Conecta por TCP con la primera dirección de la API que responda antes de `deadline`.

    No es `socket.create_connection`: esa da a cada dirección el timeout entero, y con varias que
    no responden (un corte de red) tardaba 40 s en rendirse, cerca del watchdog.
    """
    error: OSError = TimeoutError(f"could not connect within {CONNECT_TIMEOUT_S} s")
    for family, kind, proto, _, address in socket.getaddrinfo(HOST, 443, type=socket.SOCK_STREAM):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        sock = socket.socket(family, kind, proto)
        sock.settimeout(min(left, ADDRESS_TIMEOUT_S))
        try:
            sock.connect(address)
            return sock
        except OSError as e:
            sock.close()
            error = e
    raise error


def open_connection() -> Connection:
    """Abre el websocket de Hyperliquid por TLS, comprobando el handshake entero."""
    deadline = time.monotonic() + CONNECT_TIMEOUT_S
    raw = connect_tcp(deadline)
    sock: ssl.SSLSocket | None = None
    try:
        raw.settimeout(max(0.1, deadline - time.monotonic()))
        sock = ssl.create_default_context().wrap_socket(raw, server_hostname=HOST)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall(handshake_request(key))
        head, rest = read_handshake(sock, deadline)
        check_handshake(head, key)
        sock.settimeout(TICK_S)
        return Connection(sock, rest)
    except BaseException:
        # wrap_socket se queda con el descriptor de `raw` (lo separa): cerrar `raw` ya no cierra
        # nada, hay que cerrar el socket TLS.
        (sock or raw).close()
        raise


# --- Lo recibido ------------------------------------------------------------------------------


def price_line(payload: bytes, t_ms: int) -> Line | None:
    """Saca la línea de precios de un mensaje de `activeAssetCtx` de BTC, o None si no es uno.

    Guarda los textos tal cual (el PC juzga, como con las velas); un campo que falta o no es un
    texto corto queda en null.

    :raises ValueError: si es de `activeAssetCtx` pero no trae un mark.
    """
    msg = json.loads(payload)
    if not isinstance(msg, dict) or msg.get("channel") != "activeAssetCtx":
        return None
    data = msg.get("data")
    if (
        not isinstance(data, dict)
        or data.get("coin") != COIN
        or not isinstance(data.get("ctx"), dict)
    ):
        raise ValueError(f"activeAssetCtx without a {COIN} ctx: {payload[:200]!r}")
    ctx = data["ctx"]

    def text(value: object) -> str | None:
        return value if isinstance(value, str) and len(value) <= MAX_FIELD_CHARS else None

    line: Line = {"t": t_ms}
    for source, name in FIELDS.items():
        line[name] = text(ctx.get(source))
    impact = ctx.get("impactPxs")
    line["impact"] = [text(v) for v in impact[:2]] if isinstance(impact, list) else None
    if line["mark"] is None:
        raise ValueError(f"activeAssetCtx without a usable markPx: {payload[:200]!r}")
    return line


def post_info(payload: dict) -> bytes:
    """Hace un POST a la API `info`, con timeout y tope de tamaño."""
    req = urllib.request.Request(
        INFO_URL, json.dumps(payload).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
        return resp.read(4096)


def clock_check(post: Callable[[dict], bytes] = post_info) -> Line:
    """Compara el reloj local con el `time` de `exchangeStatus`; devuelve la línea `clock`.

    El desvío es su hora menos el punto medio de la petición; con un error, la línea lo dice.
    """
    t0 = time.time()
    try:
        body = post({"type": "exchangeStatus"})
        t1 = time.time()
        server = json.loads(body)["time"]
        if not isinstance(server, int):
            raise ValueError(f"time is not an integer: {server!r}")
    except Exception as e:  # cualquier fallo es un reloj sin comprobar, nunca una caída
        return {"t": ms(time.time()), "ev": "clock", "error": error_text(e)}
    return {
        "t": ms(t1),
        "ev": "clock",
        "skew_ms": server - ms((t0 + t1) / 2),
        "rtt_ms": ms(t1 - t0),
    }


def ping(url: str | None, body: str) -> None:
    """Avisa a Healthchecks.io de una hora buena. Un fallo solo se anota; la URL no se imprime."""
    if not url:
        return
    if not HEALTHCHECK_URL.fullmatch(url):
        log(f"healthcheck: ${HEALTHCHECK_ENV} is not an hc-ping.com URL; not pinging")
        return
    req = urllib.request.Request(url, body.encode(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            resp.read(100)
    except Exception as e:  # el aviso no puede tumbar la grabación
        log(f"healthcheck: ping failed ({type(e).__name__})")


# --- La cobertura -----------------------------------------------------------------------------


class Hours:
    """Lleva, hora a hora, qué parte tuvo el mark seguido y con qué reloj.

    Un tramo entre dos mensajes de precios cuenta si llegan a menos de `MAX_GAP_MS` sin un
    `start`, `connect`, `disconnect` o `stop` en medio, y con una comprobación buena del reloj
    (desvío de hasta `CLOCK_TOLERANCE_MS`) de hace menos de `CLOCK_VALID_MS`. Un tramo que cruza
    la hora se reparte. Las horas son las de llegada. Cuenta también cuántas veces cambió el mark:
    un canal que siguiera mandando el mismo valor pasaría por cubierto.
    """

    BREAKS = frozenset({"start", "connect", "disconnect", "stop"})

    def __init__(self) -> None:
        self.prev: int | None = None
        self.clock_t: int | None = None
        self.clock_ok = False
        self.last_mark: str | None = None
        self.stats: dict[int, dict] = {}

    def hour(self, h: int) -> dict:
        """Devuelve los contadores de la hora `h` (horas desde 1970), creándolos si faltan."""
        return self.stats.setdefault(
            h,
            {"covered_ms": 0, "messages": 0, "mark_changes": 0, "max_gap_ms": 0, "disconnects": 0,
             "clock_max_skew_ms": None, "clock_max_rtt_ms": None, "clock_errors": 0},
        )  # fmt: skip

    def feed(self, line: Line) -> None:
        """Tiene en cuenta una línea, en el orden en que se escribió."""
        t, ev = line["t"], line.get("ev")
        stats = self.hour(t // HOUR_MS)
        if ev is None:
            stats["messages"] += 1
            if self.last_mark is not None and line.get("mark") != self.last_mark:
                stats["mark_changes"] += 1
            self.last_mark = line.get("mark")
            if self.prev is not None:
                gap = t - self.prev
                stats["max_gap_ms"] = max(stats["max_gap_ms"], gap)
                clock_ok = (
                    self.clock_ok
                    and self.clock_t is not None
                    and t - self.clock_t <= CLOCK_VALID_MS
                )
                if 0 <= gap <= MAX_GAP_MS and clock_ok:
                    self._cover(self.prev, t)
            self.prev = t
        elif ev == "clock":
            if "skew_ms" in line:
                self.clock_t, self.clock_ok = t, abs(line["skew_ms"]) <= CLOCK_TOLERANCE_MS
                stats["clock_max_skew_ms"] = max_abs(stats["clock_max_skew_ms"], line["skew_ms"])
                stats["clock_max_rtt_ms"] = max_abs(stats["clock_max_rtt_ms"], line["rtt_ms"])
            else:
                stats["clock_errors"] += 1
        elif ev in self.BREAKS:
            if ev == "disconnect":
                stats["disconnects"] += 1
            self.prev = None

    def _cover(self, a: int, b: int) -> None:
        """Suma el tramo [a, b] a las horas que toca."""
        while a < b:
            h = a // HOUR_MS
            end = min(b, (h + 1) * HOUR_MS)
            self.hour(h)["covered_ms"] += end - a
            a = end

    def summary(self, h: int, t_ms: int) -> Line:
        """Devuelve la línea `hour` con la cobertura y el reloj de la hora `h`, y la olvida."""
        stats = self.hour(h)
        for old in [k for k in self.stats if k <= h]:
            del self.stats[old]
        return {
            "t": t_ms,
            "ev": "hour",
            "hour": datetime.fromtimestamp(h * 3600, UTC).strftime("%Y-%m-%dT%H"),
            "coverage": round(stats["covered_ms"] / HOUR_MS, 4),
            **{k: v for k, v in stats.items() if k != "covered_ms"},
        }


def max_abs(old: int | None, new: int) -> int:
    """Devuelve el mayor en valor absoluto (el desvío puede ser negativo); `old` puede faltar."""
    return new if old is None or abs(new) > abs(old) else old


def describe_hour(summary: Line) -> str:
    """Escribe la línea `hour` para el journal."""
    return (
        f"hour {summary['hour']}: coverage {summary['coverage']:.2%}, "
        f"{summary['messages']} messages, {summary['mark_changes']} mark changes, "
        f"max gap {summary['max_gap_ms'] / 1000:.1f} s, "
        f"{summary['disconnects']} disconnects, clock skew {summary['clock_max_skew_ms']} ms, "
        f"rtt {summary['clock_max_rtt_ms']} ms, {summary['clock_errors']} clock errors"
    )


# --- Los archivos -----------------------------------------------------------------------------


def valid_lines(raw_lines: Iterable[bytes]) -> Iterator[tuple[bytes, Line]]:
    """Da, una a una, las líneas válidas de un archivo: un objeto JSON con su `t` entero.

    Con el texto tal cual (con su salto de línea) y ya leída. Una línea sin salto final está a
    medias (el proceso murió escribiéndola) y se descarta, igual que cualquiera que no se entienda.
    Nunca tiene más de una línea en memoria: una hora puede ocupar decenas de MB.
    """
    for raw in raw_lines:
        if not raw.endswith(b"\n"):
            continue
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if isinstance(line, dict) and isinstance(line.get("t"), int):
            yield raw, line


def fsync_dir(path: Path) -> None:
    """Fuerza a disco las entradas de un directorio: un enlace nuevo solo no aguanta un apagón."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def seal_file(tmp: Path, marks: Path) -> Path | None:
    """Comprime el temporal `tmp` en `marks/<primera>_<última>.jsonl.gz` y lo borra.

    Solo con las líneas válidas (`valid_lines`); sin ninguna, solo lo borra y devuelve None. Lee y
    comprime línea a línea: la memoria no crece con el tamaño de la hora. Nunca sobrescribe: si el
    nombre ya existe con el mismo contenido (un sellado cortado tras enlazar), vale ese; si con
    otro, añade `-2`, `-3`…
    """
    part = tmp.with_name(tmp.name + ".gz.part")
    part.unlink(missing_ok=True)
    first = last = None
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "wb") as f, open(tmp, "rb") as source:
        with gzip.GzipFile(fileobj=f, mode="wb", mtime=0) as z:
            for raw, line in valid_lines(source):
                z.write(raw)
                first = line["t"] if first is None else first
                last = line["t"]
        f.flush()
        os.fsync(f.fileno())
    if first is None or last is None:
        part.unlink()
        tmp.unlink()
        return None
    base = f"{stamp(first)}_{stamp(last)}"
    n = 1
    while True:
        target = marks / (f"{base}.jsonl.gz" if n == 1 else f"{base}-{n}.jsonl.gz")
        try:
            os.link(part, target)
            break
        except FileExistsError:
            if filecmp.cmp(part, target, shallow=False):
                break
            n += 1
    fsync_dir(marks)
    part.unlink()
    tmp.unlink()
    fsync_dir(tmp.parent)
    return target


class Store:
    """La hora en curso en `marks-tmp/`, una línea JSON por llamada, y su sellado en `marks/`."""

    def __init__(self, root: Path) -> None:
        self.marks = root / "marks"
        self.tmp = root / "marks-tmp"
        self.marks.mkdir(mode=0o755, exist_ok=True)
        self.tmp.mkdir(mode=0o755, exist_ok=True)
        self.file: BinaryIO | None = None
        self.path: Path | None = None
        self.hour: int | None = None
        self.size = 0

    def recover(self) -> list[Path]:
        """Sella lo que dejó un proceso cortado y devuelve lo sellado, en orden."""
        for part in self.tmp.glob("*.part"):
            part.unlink()
        sealed = [seal_file(tmp, self.marks) for tmp in sorted(self.tmp.glob("*.jsonl"))]
        return [p for p in sealed if p is not None]

    def append(self, line: Line) -> None:
        """Escribe `line` en el temporal de la hora en curso (lo abre si hace falta), con flush."""
        if self.file is None:
            self.path = self.tmp / f"{stamp(line['t'])}.{os.getpid()}.jsonl"
            self.file = open(self.path, "xb")  # vive lo que dura la hora
            self.hour, self.size = line["t"] // HOUR_MS, 0
        data = json.dumps(line, separators=(",", ":")).encode() + b"\n"
        self.file.write(data)
        self.file.flush()
        self.size += len(data)

    def seal(self) -> Path | None:
        """Cierra el temporal y lo sella; devuelve el archivo sellado (None si no había)."""
        if self.file is None or self.path is None:
            return None
        self.file.close()
        self.file, self.hour, self.size = None, None, 0
        return seal_file(self.path, self.marks)


# --- El grabador ------------------------------------------------------------------------------


def notify(state: str) -> None:
    """Le dice algo a systemd por `$NOTIFY_SOCKET` (READY=1, WATCHDOG=1…); sin él, nada."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.connect(address)
        s.sendall(state.encode())


class Recorder:
    """Graba sin parar: conecta, se suscribe, escribe, sella cada hora y reconecta si cae."""

    def __init__(
        self,
        root: Path,
        connect: Callable[[], Connection] = open_connection,
        check_clock: Callable[[], Line] = clock_check,
        url: str | None = None,
    ) -> None:
        self.root = root
        self.store = Store(root)
        self.hours = Hours()
        self.connect = connect
        self.check_clock = check_clock
        self.url = url
        self.stopping = False
        self.results: queue.SimpleQueue[Line] = queue.SimpleQueue()
        self.next_clock = 0.0
        self.next_disk = 0.0
        self.next_watchdog = 0.0
        self.paused: str | None = None  # por qué no se escriben precios ahora, si no se escriben

    def stop(self, signum: int = 0, frame: FrameType | None = None) -> None:
        """Pide parar al acabar la vuelta en curso (lo llama SIGTERM)."""
        self.stopping = True

    def record(self, line: Line) -> None:
        """Escribe una línea, cerrando antes la hora en curso si `line` es de otra.

        La línea cuenta antes de cerrar: el tramo que cruza la frontera también es de esa hora.
        También se cierra si la hora va hacia atrás (el reloj saltó, p. ej. NTP corrigiendo un
        arranque adelantado): si no, un archivo acumularía horas y horas. Una `clock` nunca la
        cierra: llega de su hilo con la hora de su respuesta, que en el cambio de hora puede ser
        de la anterior, y partiría la hora en archivos de más. Un salto real lo cierra el
        siguiente precio.
        """
        if line.get("ev") is None and self.paused:
            return
        self.hours.feed(line)
        hour = line["t"] // HOUR_MS
        if self.store.hour is not None and hour != self.store.hour and line.get("ev") != "clock":
            self.close_hour(line["t"])
        self.store.append(line)

    def event(self, ev: str, journal: bool = True, **fields: object) -> None:
        """Escribe una línea de evento y, si `journal`, la enseña."""
        line: Line = {"t": ms(time.time()), "ev": ev, **fields}
        self.record(line)
        if journal:
            log(" ".join([ev, *(f"{k}={v}" for k, v in fields.items())]))

    def close_hour(self, now_ms: int) -> None:
        """Apunta la cobertura de la hora en curso, la sella y, si fue buena, avisa."""
        hour = self.store.hour
        if hour is None:
            return
        summary = self.hours.summary(hour, now_ms)
        self.store.append(summary)
        sealed = self.store.seal()
        log(f"{describe_hour(summary)}; sealed {sealed.name if sealed else 'nothing'}")
        if summary["coverage"] >= MIN_COVERAGE:
            body = f"{summary['hour']} coverage {summary['coverage']:.2%}\n"
            in_background(lambda: ping(self.url, body))

    def tick(self) -> None:
        """Lo que se hace cada segundo, llegue algo o no: watchdog, reloj, disco y fin de hora."""
        now = time.time()
        if now >= self.next_watchdog:
            notify("WATCHDOG=1")
            self.next_watchdog = now + WATCHDOG_EVERY_S
        while not self.results.empty():
            line = self.results.get()
            self.record(line)
            if "error" in line or abs(line["skew_ms"]) > CLOCK_TOLERANCE_MS:
                log(f"clock: {line}")
        if now >= self.next_clock:
            self.next_clock = now + CLOCK_EVERY_S
            in_background(lambda: self.results.put(self.check_clock()))
        if now >= self.next_disk:
            self.next_disk = now + DISK_EVERY_S
            self.check_space()
        # Un tramo que cruza la hora cuenta para las dos: se espera a ver si llega a tiempo el
        # siguiente mensaje (record) antes de cerrarla.
        if self.store.hour is not None and ms(now) >= (self.store.hour + 1) * HOUR_MS + MAX_GAP_MS:
            self.close_hour(ms(now))

    def check_space(self) -> None:
        """Deja de escribir precios con el disco casi lleno o la hora desmesurada, y lo anota."""
        free = shutil.disk_usage(self.root).free
        reason = None
        if free < MIN_FREE_BYTES:
            reason = f"only {free} bytes free, below {MIN_FREE_BYTES}"
        elif self.store.size > MAX_SEGMENT_BYTES:
            reason = f"this hour already takes {self.store.size} bytes"
        if reason != self.paused:
            self.paused = reason
            if reason:
                self.event("paused", why=reason)
            else:
                self.event("resumed")

    def wait(self, seconds: float) -> None:
        """Espera sin dejar de atender `tick`, o hasta que pidan parar."""
        end = time.monotonic() + seconds
        while not self.stopping and time.monotonic() < end:
            self.tick()
            time.sleep(min(TICK_S, max(0.0, end - time.monotonic())))

    def session(self, conn: Connection) -> None:
        """Se suscribe y graba hasta que la conexión caiga o pidan parar."""
        conn.send_text(SUBSCRIBE)
        last_data = last_ping = time.monotonic()
        while not self.stopping:
            self.tick()
            messages = conn.receive()
            t = ms(time.time())
            for payload in messages:
                try:
                    line = price_line(payload, t)
                    if line is None:
                        self.note_other_message(payload)
                        continue
                except (ValueError, RecursionError) as e:  # JSON roto o anidado sin fin
                    self.event("bad", why=error_text(e))
                    continue
                self.record(line)
                last_data = time.monotonic()
            now = time.monotonic()
            if now - last_data > SILENCE_S:
                raise TimeoutError(f"no {COIN} activeAssetCtx for {SILENCE_S} s")
            if now - last_ping >= PING_EVERY_S:
                conn.send_text({"method": "ping"})
                last_ping = now

    def note_other_message(self, payload: bytes) -> None:
        """Anota la suscripción y los errores del servidor; lo demás (los pong) se ignora."""
        msg = json.loads(payload)
        channel = msg.get("channel") if isinstance(msg, dict) else None
        if channel == "subscriptionResponse":
            self.event("subscribed")
        elif channel == "error":
            # Escapado: un salto de línea del servidor no puede fingir líneas en el journal.
            self.event("error", why=json.dumps(msg.get("data"))[:200])

    def connect_and_record(self) -> bool:
        """Abre una conexión y graba con ella hasta que caiga; dice si duró `LONG_LIVED_S`."""
        try:
            conn = self.connect()
        except (OSError, ProtocolError, Closed) as e:
            self.event("disconnect", why=error_text(e, "connect failed: "))
            return False
        started = time.monotonic()
        self.event("connect")
        why = "stopping"
        try:
            self.session(conn)
        except (OSError, ProtocolError, Closed) as e:
            why = error_text(e)
        finally:
            conn.close()
        self.event("disconnect", why=why)
        return time.monotonic() - started >= LONG_LIVED_S

    def count_earlier_runs(self) -> None:
        """Suma a la cobertura de la hora en curso lo que ya grabaron en ella otros procesos.

        Son los archivos sellados cuyo nombre empieza por esta hora (`AAAAMMDDTHH`).
        """
        hour = stamp(ms(time.time()))[: len("20261115T15")]
        for path in sorted(self.store.marks.glob(f"{hour}*.jsonl.gz")):
            with gzip.open(path, "rb") as f:
                for _, line in valid_lines(f):
                    self.hours.feed(line)

    def run(self) -> int:
        """Graba hasta que pidan parar; sella lo pendiente y devuelve 0."""
        for path in self.store.recover():
            log(f"sealed what a stopped run left: {path.name}")
        self.count_earlier_runs()
        self.event("start", code=Path(__file__).resolve().parent.name, pid=os.getpid())
        notify("READY=1")
        attempt = 0
        while not self.stopping:
            self.tick()
            if self.connect_and_record():
                attempt = 0
            self.wait(BACKOFF_S[min(attempt, len(BACKOFF_S) - 1)])
            attempt += 1
        notify("STOPPING=1")
        self.event("stop")
        sealed = self.store.seal()
        log(f"stopped; sealed {sealed.name if sealed else 'nothing'}")
        return 0


def main() -> int:
    """Lee los argumentos, comprueba el directorio y graba hasta que lo paren."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument(
        "--dir",
        type=Path,
        default=os.environ.get("STATE_DIRECTORY"),
        help="dónde grabar (por defecto, $STATE_DIRECTORY de systemd)",
    )
    parser.add_argument(
        "--seal",
        action="store_true",
        help="solo sellar lo que dejó en marks-tmp/ un proceso cortado, y salir",
    )
    args = parser.parse_args()
    if args.dir is None:
        print("hl-mark-recorder: pass --dir or run it under systemd", file=sys.stderr)
        return 2
    root: Path = args.dir
    try:
        usable = root.is_dir() and os.access(root, os.W_OK)
    except OSError:
        usable = False
    if not usable:
        print(f"hl-mark-recorder: {root} is not a writable directory", file=sys.stderr)
        return 2
    if args.seal:
        for path in Store(root).recover():
            print(f"sealed {path.name}")
        return 0
    recorder = Recorder(root, url=os.environ.get(HEALTHCHECK_ENV))
    signal.signal(signal.SIGTERM, recorder.stop)
    signal.signal(signal.SIGINT, recorder.stop)
    return recorder.run()


if __name__ == "__main__":
    sys.exit(main())
