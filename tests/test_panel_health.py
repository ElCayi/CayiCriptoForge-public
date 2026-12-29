"""El estado del servidor en la barra (panel/health.py), contra un Healthchecks.io falso local."""

import json
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cayiforge.panel import __main__ as cli
from cayiforge.panel import health
from cayiforge.panel.api import create_app
from cayiforge.panel.health import ServerHealth

# Con la forma de una de verdad, pero inventada: la clave y la firma no son de nadie.
KEY = "0f1e2d3c-fake-4b5a-badge-key0secret9"
SIG = "Zq7xW2pL"
PATH = f"/badge/{KEY}/{SIG}-2/cayiforge.json"
UP: dict[str, object] = {"status": "up", "total": 1, "grace": 0, "down": 0}
# Nadie escucha en el puerto 9 (discard): sin conexión.
CLOSED = "http://127.0.0.1:9"
# El panel solo responde a 127.0.0.1 o localhost (TrustedHostMiddleware).
PANEL = "http://127.0.0.1"


@dataclass
class Fake:
    """Lo que responde el Healthchecks.io falso, y lo que le han pedido."""

    origin: str
    code: int = 200
    body: bytes = b""
    delay: float = 0.0
    # Segundos entre byte y byte de la respuesta entera, cabeceras incluidas (un badge que gotea),
    # o 0 para mandarla de una vez.
    drip: float = 0.0
    # El Content-Length que anuncia, si no es el del cuerpo, y los segundos que calla tras él.
    length: int | None = None
    stall: float = 0.0
    headers: dict[str, str] = field(default_factory=dict[str, str])
    paths: list[str] = field(default_factory=list[str])

    def badge(self, **doc: object) -> None:
        """Responde 200 con el JSON `doc`."""
        self.code = 200
        self.body = json.dumps(doc).encode()

    @property
    def url(self) -> str:
        return self.origin + PATH


@pytest.fixture
def fake() -> Iterator[Fake]:
    """Un Healthchecks.io falso en 127.0.0.1, en un puerto libre, mientras dura la prueba."""
    state = Fake(origin="")
    # Al acabar la prueba, corta las esperas de lo que aún esté respondiendo.
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            state.paths.append(self.path)
            done.wait(state.delay)
            # El panel corta la conexión cuando se cansa de esperar: no es un fallo del falso, y
            # su traza saldría suelta en otra prueba.
            try:
                if state.drip:
                    self.drip()
                else:
                    self.respond()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def respond(self) -> None:
            self.send_response(state.code)
            for name, value in state.headers.items():
                self.send_header(name, value)
            length = len(state.body) if state.length is None else state.length
            self.send_header("Content-Length", str(length))
            self.end_headers()
            self.wfile.write(state.body)
            done.wait(state.stall)

        def drip(self) -> None:
            head = f"HTTP/1.1 {state.code} OK\r\nContent-Length: {len(state.body)}\r\n\r\n"
            for byte in head.encode() + state.body:
                if done.wait(state.drip):
                    return
                self.wfile.write(bytes([byte]))
                self.wfile.flush()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.origin = f"http://127.0.0.1:{server.server_address[1]}"
    # Con el sondeo de fábrica (0,5 s), shutdown tarda eso en cada prueba.
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    try:
        yield state
    finally:
        done.set()
        server.shutdown()
        server.server_close()


def check(fake: Fake, url: str | None = None, timeout: float = health.TIMEOUT) -> dict[str, str]:
    """El estado que da un ServerHealth del badge falso (o de `url`), sin caché."""
    return ServerHealth(url or fake.url, origin=fake.origin, ttl=0, timeout=timeout).status()


@pytest.mark.parametrize(
    ("doc", "status", "text"),
    [
        ({"status": "up", "total": 2, "grace": 0, "down": 0}, "up", "● server"),
        ({"status": "late", "total": 2, "grace": 1, "down": 0}, "up", "● server"),
        ({"status": "down", "total": 2, "grace": 0, "down": 1}, "down", "✕ server down"),
    ],
)
def test_up_down_and_late_counted_as_up(
    fake: Fake, doc: dict[str, object], status: str, text: str
) -> None:
    fake.badge(**doc)
    got = check(fake)
    assert (got["status"], got["text"]) == (status, text)
    assert fake.paths == [PATH]
    assert got["help"].startswith(health.ABOUT)


def test_down_says_how_many(fake: Fake) -> None:
    fake.badge(status="down", total=3, grace=0, down=2)
    assert check(fake)["help"].endswith("Ahora: 2 de 3 checks caídos.")


def test_a_tag_without_checks_is_not_green(fake: Fake) -> None:
    """Una etiqueta mal escrita da `up` con total 0: no puede parecer "todo bien"."""
    fake.badge(status="up", total=0, grace=0, down=0)
    got = check(fake)
    assert (got["status"], got["text"]) == ("unknown", "? server")
    assert "no tiene ningún check" in got["help"]


@pytest.mark.parametrize(
    ("body", "code", "why"),
    [
        (b"{not json", 200, "no es la de un badge"),
        (b'["up"]', 200, "no es la de un badge"),
        (b'{"status": "up"}', 200, "no es la de un badge"),
        (b'{"status": "up", "total": true}', 200, "no es la de un badge"),
        (b'{"status": "paused", "total": 1}', 200, "no es la de un badge"),
        (b"x" * (health.MAX_BYTES + 1), 200, "no es la de un badge"),
        (b"", 404, "HTTP 404 (la firma"),
        (b"slow down", 429, "HTTP 429 (demasiadas"),
        (b"", 500, "HTTP 500."),
    ],
)
def test_bad_answers_and_http_errors_are_grey(fake: Fake, body: bytes, code: int, why: str) -> None:
    fake.code = code
    fake.body = body
    got = check(fake)
    assert (got["status"], got["text"]) == ("unknown", "? server")
    assert why in got["help"]


def test_a_timeout_is_grey(fake: Fake) -> None:
    fake.badge(**UP)
    fake.delay = 1.0
    got = check(fake, timeout=0.2)
    assert got["status"] == "unknown"
    assert "no responde en 0.2 s" in got["help"]


def test_a_dripping_badge_does_not_hold_the_panel(fake: Fake) -> None:
    """Un badge que gotea: el plazo es para toda la petición, y otra a la vez no la espera.

    Un byte cada 0,1 s nunca agota el timeout de cada operación (0,5 s), pero la respuesta entera
    tardaría más de 8 s. Gotea desde la primera línea, así que el plazo vale también para las
    cabeceras, no solo para el cuerpo.
    """
    fake.badge(**UP)
    fake.drip = 0.1
    hc = ServerHealth(fake.url, origin=fake.origin, ttl=0, timeout=0.5)
    first: list[dict[str, str]] = []
    start = time.monotonic()
    asking = threading.Thread(target=lambda: first.append(hc.status()))
    asking.start()
    time.sleep(0.1)
    second = hc.status()
    waited = time.monotonic() - start - 0.1
    asking.join(5)
    took = time.monotonic() - start
    assert waited < 0.2
    assert second["status"] == "unknown"
    assert second["help"].endswith(health.ASKING)
    assert first[0]["status"] == "unknown"
    assert "no responde en 0.5 s" in first[0]["help"]
    assert took < 0.5 + 0.5
    # La petición colgada sigue en su hilo: la siguiente no abre otra encima.
    start = time.monotonic()
    assert "no responde en 0.5 s" in hc.status()["help"]
    assert time.monotonic() - start < 0.2
    assert fake.paths == [PATH]


def test_two_at_once_ask_once(fake: Fake) -> None:
    """Mientras una pide, la otra no pide también: dice que se está consultando."""
    fake.badge(**UP)
    fake.delay = 0.3
    hc = ServerHealth(fake.url, origin=fake.origin, ttl=60)
    got: list[dict[str, str]] = []
    both = [threading.Thread(target=lambda: got.append(hc.status())) for _ in range(2)]
    for thread in both:
        thread.start()
    for thread in both:
        thread.join(5)
    assert fake.paths == [PATH]
    assert sorted(answer["status"] for answer in got) == ["unknown", "up"]


def test_a_429_is_kept_too(fake: Fake) -> None:
    """Lo que no se sabe también se guarda: ante un 429, no insistir en cada petición."""
    fake.code = 429
    now = [1000.0]
    hc = ServerHealth(fake.url, origin=fake.origin, ttl=60, clock=lambda: now[0])
    assert "HTTP 429" in hc.status()["help"]
    now[0] += 30
    assert "HTTP 429" in hc.status()["help"]
    assert fake.paths == [PATH]


def test_a_valid_badge_over_4_kb_is_not_read(fake: Fake) -> None:
    """Un JSON válido de más de 4 KB no es un badge, y no se lee entero.

    El falso anuncia mucho más de lo que manda y luego calla: quien lo leyera entero se quedaría
    esperando hasta el plazo.
    """
    fake.badge(**UP)
    fake.body += b" " * health.MAX_BYTES
    fake.length = 10 * health.MAX_BYTES
    fake.stall = 2.0
    got = check(fake, timeout=1.0)
    assert got["status"] == "unknown"
    assert got["help"].endswith(health.NOT_A_BADGE)


def test_no_connection_is_grey() -> None:
    closed = ServerHealth(CLOSED + PATH, origin=CLOSED, ttl=0)
    got = closed.status()
    assert got["status"] == "unknown"
    assert "no se puede conectar" in got["help"]


def test_redirects_are_not_followed(fake: Fake) -> None:
    """Ni a otro sitio ni al mismo: un 3xx es no saber."""
    fake.code = 302
    fake.headers = {"Location": fake.origin + "/elsewhere.json"}
    got = check(fake)
    assert got["status"] == "unknown"
    assert "HTTP 302" in got["help"]
    assert fake.paths == [PATH]


@pytest.mark.parametrize(
    "url",
    [
        # El de 3 estados, el de SVG y el de Shields.io.
        f"/badge/{KEY}/{SIG}/cayiforge.json",
        f"/badge/{KEY}/{SIG}-2/cayiforge.svg",
        f"/badge/{KEY}/{SIG}-2/cayiforge.shields",
        f"/badge/{KEY}/{SIG}-2/cayiforge.json?x=1",
        f"/badge/{KEY}/{SIG}-2/cayiforge.json#x",
        f"/badge/{KEY}/short-2/cayiforge.json",
        f"/ping/{KEY}",
        # Lo que http.client no puede pedir: espacios, controles (urlsplit quita el tabulador) y
        # lo que no es ASCII. El problema es la URL, no la respuesta.
        f"/badge/{KEY}/{SIG}-2/some name.json",
        f"/badge/{KEY}/{SIG}-2/some\tname.json",
        f"/badge/{KEY}/{SIG}-2/some\x7fname.json",
        f"/badge/{KEY}/{SIG}-2/café.json",
        f"/badge/ключ/{SIG}-2/cayiforge.json",
    ],
)
def test_only_two_state_json_badges_are_asked(fake: Fake, url: str) -> None:
    got = check(fake, fake.origin + url)
    assert got["status"] == "unknown"
    assert "no es la URL JSON de 2 estados" in got["help"]
    assert fake.paths == []


def test_only_the_origin_is_asked(fake: Fake) -> None:
    """Otro host, otro esquema, otro puerto o con usuario: nada."""
    port = int(fake.origin.rsplit(":", 1)[1])
    for other in [
        f"http://localhost:{port}",
        f"https://127.0.0.1:{port}",
        f"http://127.0.0.1:{port + 1}",
        f"http://user@127.0.0.1:{port}",
    ]:
        got = check(fake, other + PATH)
        assert got["status"] == "unknown"
        assert "no es la URL JSON de 2 estados" in got["help"]
    assert fake.paths == []


def test_the_real_origin_is_healthchecks_io() -> None:
    assert health.ORIGIN == "https://healthchecks.io"
    real = ServerHealth(f"https://healthchecks.io/badge/{KEY}/{SIG}-2.json")
    assert real._allowed()  # pyright: ignore[reportPrivateUsage]
    elsewhere = ServerHealth(f"https://healthchecks.io.evil.example/badge/{KEY}/{SIG}-2.json")
    assert not elsewhere._allowed()  # pyright: ignore[reportPrivateUsage]


def test_the_answer_is_kept_for_its_ttl(fake: Fake) -> None:
    now = [1000.0]
    hc = ServerHealth(fake.url, origin=fake.origin, ttl=60, clock=lambda: now[0])
    fake.badge(**UP)
    assert hc.status()["status"] == "up"
    fake.badge(status="down", total=1, grace=0, down=1)
    now[0] += 59
    assert hc.status()["status"] == "up"
    assert len(fake.paths) == 1
    now[0] += 2
    assert hc.status()["status"] == "down"
    assert len(fake.paths) == 2


def test_without_the_variable_no_indicator_and_no_request(
    fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sin variable (o vacía), ni indicador ni petición."""
    monkeypatch.delenv(health.ENV, raising=False)
    assert ServerHealth.from_env() is None
    monkeypatch.setenv(health.ENV, "  ")
    assert ServerHealth.from_env() is None
    client = TestClient(create_app(tmp_path, shelves_root=tmp_path), base_url=PANEL)
    response = client.get("/api/server")
    assert response.status_code == 200
    assert response.json() is None
    assert fake.paths == []


def test_from_env_reads_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(health.ENV, f" https://healthchecks.io/badge/{KEY}/{SIG}-2.json\n")
    hc = ServerHealth.from_env()
    assert hc is not None
    assert hc._allowed()  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("answer", ["up", "404", "broken", "refused", "invalid"])
def test_the_url_never_leaves(
    fake: Fake,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    answer: str,
) -> None:
    """Ni en ninguna respuesta de /api/*, ni en el repr, ni en lo que se escribe."""
    url, origin = fake.url, fake.origin
    if answer == "up":
        fake.badge(**UP)
    elif answer == "404":
        fake.code = 404
    elif answer == "broken":
        fake.body = KEY.encode()
    elif answer == "refused":
        # Con su origen, para que llegue a conectar (y falle): si no, _allowed() lo pararía antes.
        url, origin = CLOSED + PATH, CLOSED
    else:
        url = fake.origin + f"/badge/{KEY}/{SIG}/cayiforge.json?{KEY}"
    hc = ServerHealth(url, origin=origin, ttl=0)
    client = TestClient(create_app(tmp_path, shelves_root=tmp_path, health=hc), base_url=PANEL)
    bodies = [
        client.get(path).text
        for path in [
            "/api/server",
            "/api/help",
            "/api/warnings",
            "/api/trials",
            "/api/runs",
            "/api/runs/nope",
            "/api/shelves/workspaces",
            "/api/server",
        ]
    ]
    out, err = capfd.readouterr()
    for secret in (KEY, SIG):
        assert all(secret not in body for body in bodies)
        assert secret not in repr(hc)
        assert secret not in out + err
    assert json.loads(bodies[0])["text"] in health.TEXT.values()


def test_the_cli_asks_healthchecks_io_and_keeps_60_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`python -m cayiforge.panel` sin argumentos: el origen y la caché de verdad."""
    built: list[ServerHealth | None] = []

    def create_app_spy(*args: object, health: ServerHealth | None = None, **kwargs: object) -> str:
        built.append(health)
        return "app"

    monkeypatch.setattr(cli, "create_app", create_app_spy)
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **_: None)
    monkeypatch.setattr(sys, "argv", ["python -m cayiforge.panel"])
    monkeypatch.setenv(health.ENV, f"https://healthchecks.io/badge/{KEY}/{SIG}-2.json")
    cli.main()
    [hc] = built
    assert repr(hc) == "ServerHealth(origin='https://healthchecks.io', ttl=60.0)"
    monkeypatch.delenv(health.ENV)
    cli.main()
    assert built[1] is None
