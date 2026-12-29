"""Una API de Hyperliquid falsa, por HTTPS en 127.0.0.1, para `cayi-recorder` y su curl.

El binario no tiene ninguna opción para mandarlo a otro sitio: un `curl` en el PATH de los tests
añade `--connect-to` y el certificado de aquí, y lanza el de verdad con el resto tal como se lo
pasan. El mismo servidor hace de Healthchecks.

Los precios son de un mercado inventado que cuadra en todos los intervalos, así que la ingesta del
PC puede cuadrar lo grabado con las velas oficiales, que salen del mismo sitio (`Market`).
"""

import json
import os
import shlex
import shutil
import ssl
import subprocess
import threading
import time
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cayiforge.data.bars import INTERVALS
from pull_fakes import MIN, ROOT, Pc, gz, stamp, step_of

HOUR = 60 * MIN
HOSTS = ("api.hyperliquid.xyz", "hc-ping.com")
# El uuid falso que .gitleaks.toml deja pasar: no es de nadie.
EXTRAS_URL = "https://hc-ping.com/7a1d4c52-extras"
CHECK_URL = "https://hc-ping.com/0f5c2a6e-1b2c-4d3e-8f90-123456789abc"
META = {
    "universe": [
        {"szDecimals": 5, "name": "BTC", "maxLeverage": 40, "marginTableId": 56},
        {"szDecimals": 4, "name": "ETH", "maxLeverage": 25, "marginTableId": 55},
    ],
    "marginTables": [[56, {"description": "", "marginTiers": []}]],
    "collateralToken": 0,
}
SCHEDULE = {"cross": "0.00045", "add": "0.00015", "tiers": {"vip": [], "mm": []}}
FEES = {"dailyUserVlm": [{"date": "2026-12-27"}], "feeSchedule": SCHEDULE, "userAddRate": "0.0"}


def now_ms() -> int:
    """La hora de este PC, en ms."""
    return int(time.time() * 1000)


def build() -> Path:
    """El `cayi-recorder` de este árbol, que solo se construye en el sandbox de Nix."""
    sandbox = subprocess.run(
        ["nix", "config", "show", "sandbox"], capture_output=True, text=True, check=False
    )
    if sandbox.stdout.strip() != "true":
        pytest.skip("nix builds without its sandbox here (server/cayi-notify/README.md)")
    cmd = ["nix", "build", f"{ROOT}#cayi-recorder", "--no-link", "--print-out-paths"]
    built = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert built.returncode == 0, built.stderr
    return Path(built.stdout.strip()) / "bin" / "cayi-recorder"


class Market:
    """Las velas y los pagos: el precio cambia cada hora, y cada minuto de una hora es igual."""

    def candle(self, interval: str, t: int, now: int) -> dict:
        """La vela que abre en `t`; si en `now` sigue abierta, con el volumen que lleva."""
        step = step_of(interval)
        prices = [50_000 + h * 7919 % 1000 for h in range(t // HOUR, (t + step - 1) // HOUR + 1)]
        minutes = min(step, now - t) // MIN
        return {"t": t, "T": t + step - 1, "s": "BTC", "i": interval,
                "o": f"{prices[0]}.0", "c": f"{prices[-1] + 1}.0", "h": f"{max(prices) + 2}.0",
                "l": f"{min(prices) - 1}.0", "v": f"{1.5 * minutes}", "n": 7 * minutes}  # fmt: skip

    def candles(self, interval: str, first: int, last: int, now: int) -> list[dict]:
        """Las velas que abren de `first` a `last`, los dos incluidos."""
        step = step_of(interval)
        return [
            self.candle(interval, t, now) for t in range(-(-first // step) * step, last + 1, step)
        ]

    def funding(self, start: int, end: int) -> list[dict]:
        """Los pagos de `start` a `end`, uno cada hora, y como mucho 500."""
        hours = range((start - 48 + HOUR - 1) // HOUR, (end - 48) // HOUR + 1)
        return [{"coin": "BTC", "fundingRate": f"0.0000{h % 90 + 10}", "premium": "-0.0004",
                 "time": h * HOUR + 48} for h in hours[:500]]  # fmt: skip


def candles_on_server(pc: Pc, market: Market, then: int) -> dict[str, bytes]:
    """Deja en el servidor las velas de los 7 intervalos pedidas en `then`, por su nombre."""
    then = then // 1000 * 1000
    files = {}
    for i in INTERVALS:
        rows = market.candles(i, then - 80 * step_of(i), then, then)
        files[f"candles/{i}/{stamp(then)}.json.gz"] = gz(rows)
    for name, data in files.items():
        pc.on_server(name, data)
    return files


def pull_clean(pc: Pc, market: Market) -> dict:
    """Hace un `--pull` de north, que tiene que aceptarlo todo sin decir nada; devuelve su línea."""
    # En la API que ve el PC, las velas oficiales de ahora, del mismo mercado.
    now = now_ms()
    rows = {i: market.candles(i, now - 400 * step_of(i), now, now) for i in INTERVALS}
    pc.api.write_text(json.dumps(rows))
    done = pc.run("--pull", "--server", "north")
    assert done.returncode == 0, done.stderr
    # Lo único que sale por stderr es que hay que tocar la llave.
    assert [line for line in done.stderr.splitlines() if "touch the key" not in line] == []
    assert "NOTE" not in done.stdout and "WARNING" not in done.stdout
    line = json.loads((pc.archive / "north" / "pulls.jsonl").read_text().splitlines()[-1])
    assert line["event"] == "accepted" and "odd" not in line, line
    return line


class Api:
    """El servidor: `requests` y `pings` apuntan lo que recibe; `instead` cambia lo que contesta.

    :param rows: las velas que tiene de cada intervalo; pocas, para no gastar el peso de un minuto.
    :param hours: las horas de historia del funding.
    """

    def __init__(self, folder: Path, rows: int = 300, hours: int = 1200) -> None:
        """Escucha en un puerto libre y deja en `folder/bin` el `curl` que llega hasta aquí."""
        self.market, self.rows = Market(), rows
        self.paid_from = now_ms() - hours * HOUR
        self.requests: list[dict] = []
        self.pings: list[tuple[str, str]] = []  # la ruta y el cuerpo
        self.ping_status = 200
        self.instead: dict[str, bytes] = {}  # por intervalo o tipo de petición
        self.skew_s = 0.0
        cert, key = folder / "api-cert.pem", folder / "api-key.pem"
        cmd = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
               "-out", str(cert), "-days", "2", "-subj", f"/CN={HOSTS[0]}",
               "-addext", "subjectAltName=" + ",".join(f"DNS:{h}" for h in HOSTS)]  # fmt: skip
        subprocess.run(cmd, check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        self.server.daemon_threads = True
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.bin, self.argv = folder / "bin", folder / "curl-argv"
        self.bin.mkdir(exist_ok=True)
        real = shutil.which("curl")
        assert real is not None
        to = " ".join(f"--connect-to {h}:443:127.0.0.1:{self.server.server_port}" for h in HOSTS)
        self.tool(
            "curl",
            f'printf "%s\\n" "$*" >> {shlex.quote(str(self.argv))}\n'
            "[[ $1 == -q ]] || exit 99\nshift\n"
            f'exec {real} -q {to} --cacert {shlex.quote(str(cert))} "$@"',
        )

    def tool(self, name: str, body: str) -> None:
        """Pone en el PATH del binario un programa `name` de bash, delante del de verdad."""
        path = self.bin / name
        path.write_text(f"#!{shutil.which('bash')}\n{body}\n")
        path.chmod(0o755)

    def close(self) -> None:
        """Deja de escuchar."""
        self.server.shutdown()
        self.server.server_close()

    def answer(self, request: dict) -> bytes:
        """Contesta como la API a `request`, o con lo que haya en `instead`."""
        req, now = request.get("req", {}), now_ms()
        what = req.get("interval") or request["type"]
        if what in self.instead:
            return self.instead[what]
        if request["type"] == "candleSnapshot":
            step = step_of(what)
            first = max(req["startTime"], (req["endTime"] // step - self.rows + 1) * step)
            return json.dumps(self.market.candles(what, first, req["endTime"], now)).encode()
        if request["type"] == "fundingHistory":
            start = max(request["startTime"], self.paid_from)
            return json.dumps(self.market.funding(start, request["endTime"])).encode()
        return json.dumps({"meta": META, "userFees": FEES}[request["type"]]).encode()

    def handler(self) -> type[BaseHTTPRequestHandler]:
        """El manejador de HTTP de este servidor."""
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                sent = self.rfile.read(int(self.headers["Content-Length"]))
                status, body = 200, b"OK"
                if self.headers["Host"] == HOSTS[0]:
                    assert self.path == "/info"
                    api.requests.append(json.loads(sent))
                    body = api.answer(api.requests[-1])
                else:
                    api.pings.append((self.path, sent.decode()))
                    api.on_ping()
                    status = api.ping_status
                self.send_response_only(status)
                self.send_header("Date", formatdate(time.time() + api.skew_s, usegmt=True))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:  # curl colgó: la respuesta era demasiado grande, o lo mataron
                    self.close_connection = True

            def log_message(self, format: str, *args: object) -> None:
                """Nada en la salida de los tests."""

        return Handler

    def on_ping(self) -> None:
        """Lo que un test quiera mirar mientras curl espera la respuesta de un aviso."""


class Recorder:
    """El binario, con su carpeta y la API falsa."""

    def __init__(self, binary: Path, tmp_path: Path, state: Path, api: Api) -> None:
        """Graba en `state`, que ya existe; deja las credenciales en `tmp_path`."""
        self.binary, self.state, self.api = binary, state, api
        self.credentials = tmp_path / "credentials"
        self.credentials.mkdir()
        self.env = {"PATH": f"{api.bin}:{os.environ['PATH']}",
                    "CREDENTIALS_DIRECTORY": str(self.credentials)}  # fmt: skip

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        """Hace una pasada, como si la anterior fuera de hace más de un minuto.

        Espera a otro segundo, que es el nombre de los archivos, y olvida el peso ya pedido.
        """
        (self.state / "tmp" / "weights").unlink(missing_ok=True)
        time.sleep(1 - time.time() % 1)
        return subprocess.run(
            [self.binary, *(args or ("candles", "--dir", str(self.state)))],
            env=self.env, capture_output=True, text=True, check=False, timeout=120,
        )  # fmt: skip

    def sealed(self) -> dict[str, bytes]:
        """Todo lo sellado, por su nombre: sin el temporal que deje una pasada muerta."""
        names = (str(p.relative_to(self.state)) for p in self.state.rglob("*.json.gz"))
        return {n: (self.state / n).read_bytes() for n in names if not n.startswith("tmp/")}

    def leftovers(self) -> set[str]:
        """Lo que queda en la carpeta de temporales, sin lo que dura entre pasadas."""
        return {p.name for p in (self.state / "tmp").iterdir()} - {
            "lock",
            "weights",
            "failed",
            "lost",
            "failed-extras",
            "lost-extras",
        }
