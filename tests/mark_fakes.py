"""Un Hyperliquid falso para los dos grabadores del mark, que hace también de Healthchecks.

Un servidor TLS en 127.0.0.1 que sigue un guion en cada conexión del websocket. El de Rust llega a
él con un `openssl` y un `curl` de mentira en su PATH, que lanzan los de verdad con otra dirección y
la CA de aquí; lo demás va tal como lo pide. El de Python, con `getaddrinfo` cambiado (`PYTHON`).
"""

import base64
import gzip
import hashlib
import json
import os
import select
import shlex
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import ClassVar

ROOT = Path(__file__).resolve().parents[1]
HOST = "api.hyperliquid.xyz"
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
TEXT, CLOSE, PING, PONG = 1, 8, 9, 10

# Los pasos de un guion: esperar, mandar unos bytes, despedirse de TLS y cortar ("bye"), cortar sin
# más ("cut") o seguir conectado sin leer ni mandar nada ("deaf").
Step = float | bytes | str


def certificate(
    folder: Path, name: str = "good", *args: str, host: str = HOST
) -> tuple[Path, Path]:
    """Un certificado para `host` firmado por la CA de `folder`; `args`, lo que tenga de malo."""
    ca, ca_key = folder / "ca.pem", folder / "ca-key.pem"
    new = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes"]
    if not ca.exists():
        cmd = [*new, "-keyout", ca_key, "-out", ca, "-days", "2", "-subj", "/CN=test CA",
               "-addext", "keyUsage=critical,keyCertSign"]  # fmt: skip
        subprocess.run(cmd, check=True, capture_output=True)
    cert, key = folder / f"{name}.pem", folder / f"{name}-key.pem"
    names = f"subjectAltName=DNS:{host},DNS:hc-ping.com"
    signed = [] if "-self" in args else ["-CA", ca, "-CAkey", ca_key]
    dates = [a for a in args if a != "-self"] or ["-days", "2"]
    cmd = [*new, "-keyout", key, "-out", cert, "-subj", f"/CN={host}", "-addext", names,
           "-addext", "basicConstraints=critical,CA:FALSE", *signed, *dates]  # fmt: skip
    subprocess.run(cmd, check=True, capture_output=True)
    return cert, key


def frame(opcode: int, payload: bytes, fin: bool = True) -> bytes:
    """Una trama como las de un servidor, sin máscara."""
    head = bytes([(0x80 if fin else 0) | opcode])
    n = len(payload)
    if n < 126:
        return head + bytes([n]) + payload
    return head + struct.pack("!BH", 126, n) + payload


def price(n: int) -> bytes:
    """El mensaje de precios número `n`, en una trama."""
    ctx = {"funding": "0.0000125", "openInterest": "37400.5", "oraclePx": f"{64949 + n}.0",
           "markPx": f"{64923 + n}.5", "midPx": None if n % 5 == 0 else "64922.5",
           "premium": "-0.0004", "impactPxs": ["64922.0", "64923.0"]}  # fmt: skip
    message = {"channel": "activeAssetCtx", "data": {"coin": "BTC", "ctx": ctx}}
    return frame(TEXT, json.dumps(message).encode())


SUBSCRIBED = frame(TEXT, b'{"channel":"subscriptionResponse","data":{}}')


def steady(first: int = 0, every: float = 0.1, n: int = 100_000) -> list[Step]:
    """Un guion de precios que no para."""
    return [SUBSCRIBED, *(x for i in range(first, first + n) for x in (price(i), every))]


class Venue:
    """El servidor. `scripts` da el guion de cada conexión del websocket; la última se repite."""

    def __init__(
        self, folder: Path, *scripts: list[Step], cert: tuple[Path, Path] | None = None
    ) -> None:
        """Escucha en un puerto libre."""
        self.scripts = list(scripts)
        self.connections = 0
        self.got: list[tuple[int, int, bytes]] = []  # conexión, tipo y cuerpo de lo que manda él
        self.posts: list[tuple[str, str]] = []  # los avisos: la ruta y el cuerpo
        self.failures: list[str] = []  # lo que falló al abrir el TLS
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(*(cert or certificate(folder)))
        self.ca = folder / "ca.pem"
        self.listener = socket.create_server(("127.0.0.1", 0), backlog=50)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        """Deja de escuchar."""
        self.listener.close()

    def _accept(self) -> None:
        while True:
            try:
                raw = self.listener.accept()[0]
            except OSError:
                return
            threading.Thread(target=self._serve, args=[raw], daemon=True).start()

    def _serve(self, raw: socket.socket) -> None:
        try:
            tls = self.context.wrap_socket(raw, server_side=True)
        except OSError as e:
            self.failures.append(str(e))
            raw.close()
            return
        with tls:
            try:
                self._answer(tls)
            except OSError:
                pass  # se fue

    def _answer(self, tls: ssl.SSLSocket) -> None:
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = tls.recv(4096)
            if not chunk:
                return
            head += chunk
        head, _, body = head.partition(b"\r\n\r\n")
        request, *lines = head.decode().split("\r\n")
        headers = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in lines)}
        if request.startswith("POST"):
            while len(body) < int(headers["content-length"]):
                body += tls.recv(4096)
            answer = b"OK"
            if headers["host"] == HOST:
                assert json.loads(body) == {"type": "exchangeStatus"}
                answer = json.dumps({"time": int(time.time() * 1000)}).encode()
            else:
                self.posts.append((request.split(" ")[1], body.decode()))
            status = (
                f"HTTP/1.1 200 OK\r\nContent-Length: {len(answer)}\r\nConnection: close\r\n\r\n"
            )
            tls.sendall(status.encode() + answer)
            return
        assert (request, headers["host"]) == ("GET /ws HTTP/1.1", HOST)
        accept = hashlib.sha1((headers["sec-websocket-key"] + GUID).encode()).digest()
        tls.sendall(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: " + base64.b64encode(accept) + b"\r\n\r\n"
        )
        n = self.connections
        self.connections += 1
        script = self.scripts[min(n, len(self.scripts) - 1)]
        heard = Ears(tls, n, self.got)
        wait = time.monotonic() + 10
        while not self.got or self.got[-1][0] != n:  # el guion empieza cuando se suscribe
            if time.monotonic() > wait:
                return
            heard.listen(0.05)
        for step in script:
            if isinstance(step, bytes):
                tls.sendall(step)
            elif isinstance(step, str):
                if step == "bye":
                    tls.unwrap()
                elif step == "deaf":
                    time.sleep(60)
                return
            else:
                heard.listen(step)
        heard.listen(60)


class Ears:
    """Lee lo que manda el grabador mientras el guion espera."""

    def __init__(self, tls: ssl.SSLSocket, n: int, got: list[tuple[int, int, bytes]]) -> None:
        """Lo apunta en `got`, como de la conexión `n`."""
        self.tls, self.n, self.got, self.buf = tls, n, got, b""

    def listen(self, seconds: float) -> None:
        """Espera `seconds` leyendo; falla si se va."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if not self.tls.pending() and not select.select([self.tls], [], [], left)[0]:
                return
            chunk = self.tls.recv(4096)
            if not chunk:
                raise ConnectionError
            self.buf += chunk
            while len(self.buf) >= 2 and len(self.buf) >= (size := 6 + (self.buf[1] & 0x7F)):
                assert self.buf[1] & 0x80 and self.buf[1] != 0xFE  # enmascarada y corta
                mask, body = self.buf[2:6], self.buf[6:size]
                clear = bytes(b ^ mask[i % 4] for i, b in enumerate(body))
                self.got.append((self.n, self.buf[0] & 0x0F, clear))
                self.buf = self.buf[size:]


class Runner:
    """Uno de los dos grabadores, en su proceso, contra un `Venue`."""

    started: ClassVar[list["subprocess.Popen[bytes]"]] = []

    def __init__(self, folder: Path, venue: Venue, binary: Path | None) -> None:
        """Con `binary`, el de Rust; sin él, el de Python."""
        self.folder, self.venue, self.binary = folder, venue, binary
        self.state = folder / "state"
        self.state.mkdir(parents=True)
        self.bin, self.argv = folder / "bin", folder / "argv"
        self.bin.mkdir()
        self.credentials = folder / "credentials"
        self.credentials.mkdir()
        self.log = folder / "log"
        self.env = {"PATH": f"{self.bin}:{os.environ['PATH']}",
                    "CREDENTIALS_DIRECTORY": str(self.credentials)}  # fmt: skip
        ca = shlex.quote(str(venue.ca))
        to = f"127.0.0.1:{venue.port}"
        log = f'printf "%s\\n" "$*" >> {shlex.quote(str(self.argv))}\n'
        self.tool("openssl", f'{log}exec {real("openssl")} "$@" -connect {to} -CAfile {ca}')
        hosts = f"--connect-to {HOST}:443:{to} --connect-to hc-ping.com:443:{to}"
        self.tool("curl", f'{log}shift\nexec {real("curl")} -q {hosts} --cacert {ca} "$@"')
        self.process: subprocess.Popen[bytes] | None = None

    def tool(self, name: str, body: str) -> None:
        """Pone en el PATH del grabador un programa `name` de bash, delante del de verdad."""
        path = self.bin / name
        path.write_text(f"#!{shutil.which('bash')}\n{body}\n")
        path.chmod(0o755)

    def command(self, *args: str) -> list[str]:
        """La orden que lo lanza."""
        if self.binary is not None:
            return [str(self.binary), "mark", "--dir", str(self.state), *args]
        ca = str(self.venue.ca)
        where = [sys.executable, "-c", PYTHON, str(self.venue.port), ca]
        return [*where, "--dir", str(self.state), *args]

    def start(self) -> "Runner":
        """Lo lanza, con su salida en `log`."""
        with open(self.log, "ab") as log:
            self.process = subprocess.Popen(
                self.command(), env=self.env, stdout=log, stderr=subprocess.STDOUT
            )
        self.started.append(self.process)
        return self

    @classmethod
    def kill_all(cls) -> None:
        """Mata los que sigan en marcha: los deja un test que falla antes de pararlos."""
        while cls.started:
            process = cls.started.pop()
            process.kill()
            process.wait()

    def seal(self) -> subprocess.CompletedProcess[str]:
        """Lo lanza con `--seal` y espera a que acabe."""
        return subprocess.run(
            self.command("--seal"), env=self.env, capture_output=True, text=True, check=False
        )

    @property
    def pid(self) -> int:
        """Su proceso."""
        assert self.process is not None
        return self.process.pid

    def children(self, name: str = "openssl") -> list[int]:
        """Sus hijos que se llaman `name`."""
        pids = []
        for task in Path(f"/proc/{self.pid}/task").iterdir():
            with suppress(OSError):  # un hilo que ha acabado entretanto
                pids += [int(pid) for pid in (task / "children").read_text().split()]
        return [pid for pid in pids if comm(pid) == name]

    def stop(self, how: signal.Signals = signal.SIGTERM, timeout: float = 20) -> int:
        """Lo para y devuelve cómo salió."""
        assert self.process is not None
        self.process.send_signal(how)
        return self.process.wait(timeout)

    def said(self) -> str:
        """Lo que ha dicho en el journal."""
        return self.log.read_text()

    def sealed(self) -> dict[str, bytes]:
        """Las horas selladas, por su nombre."""
        return {p.name: p.read_bytes() for p in sorted((self.state / "marks").iterdir())}

    def lines(self) -> list[dict]:
        """Las líneas de todo lo sellado, en orden."""
        text = b"".join(gzip.decompress(data) for data in self.sealed().values())
        return [json.loads(line) for line in text.splitlines()]

    def writing(self) -> bytes:
        """Lo que hay en la hora en curso."""
        written = b""
        for path in (self.state / "marks-tmp").glob("*.jsonl"):
            with suppress(FileNotFoundError):  # sellado entretanto
                written += path.read_bytes()
        return written

    def left(self) -> set[str]:
        """Lo que queda en su carpeta temporal."""
        return {p.name for p in (self.state / "marks-tmp").iterdir()} - {"lock"}


# El de Python, que no tiene opciones para mandarlo a otro sitio.
PYTHON = f"""
import os, socket, sys
port, ca = int(sys.argv[1]), sys.argv[2]
os.environ["SSL_CERT_FILE"] = ca
sys.path.insert(0, {str(ROOT / "server" / "hl-recorder")!r})
import hl_mark_recorder as mark
def here(host, *args, **kwargs):
    assert host == mark.HOST
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
socket.getaddrinfo = here
sys.argv[1:] = sys.argv[3:]
sys.exit(mark.main())
"""


def real(name: str) -> str:
    """Dónde está el programa de verdad."""
    path = shutil.which(name)
    assert path is not None
    return path


def comm(pid: int) -> str:
    """Cómo se llama un proceso; vacío si ya no está."""
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""


def wait_for(what: Callable[[], object], timeout: float = 20) -> None:
    """Espera a que `what` sea verdad."""
    end = time.monotonic() + timeout
    while not what():
        assert time.monotonic() < end, "it never happened"
        time.sleep(0.02)
