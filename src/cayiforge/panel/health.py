"""El estado del servidor en la barra del panel, del badge de Healthchecks.io (Vig2, docs/panel.md).

El servidor que graba Hyperliquid avisa a Healthchecks.io en cada grabación, y Healthchecks.io
manda un correo si deja de hacerlo. El badge de una etiqueta dice en JSON si todos sus checks están
al día: lo pide el servidor del panel, nunca el navegador, así que su URL (privada: quien la tenga
ve el estado) no llega a la página, ni a sus herramientas ni a ningún Referer. Va por la variable
de entorno ENV; sin ella, el panel no enseña nada ni pide nada.

La forma del JSON, del código de healthchecks (`hc/api/views.py`, `badge`): `{"status": "up" |
"down", "total": n, "grace": n, "down": n}` en las URL de 2 estados (las que acaban en `-2.json` o
`-2/<etiqueta>.json`).

Lo que sale en la barra (VS-a1, 2 estados):
- `up`, "● server": todos los checks de la etiqueta al día, o aún en su margen (`late`, que solo
  dan las URL de 3 estados).
- `down`, "✕ server down": alguno caído.
- `unknown`, "? server", en todo lo demás: la URL no es la de un badge JSON de 2 estados en
  `ORIGIN` (y entonces no se pide), no responde, responde algo que no es 200 (también una
  redirección), su respuesta no es la de un badge, o la etiqueta no tiene checks (`up` con `total`
  0): una etiqueta mal escrita no puede parecer "todo bien".
"""

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Literal, override
from urllib.parse import urlsplit

ENV = "CAYIFORGE_HEALTHCHECKS_BADGE"
ORIGIN = "https://healthchecks.io"
# Healthchecks.io pide no pasar de 100 peticiones por minuto; con esto, una por minuto como mucho,
# tenga el panel las pestañas que tenga.
TTL = 60.0
TIMEOUT = 3.0
# Un badge responde con unas decenas de bytes: más es que no es un badge.
MAX_BYTES = 4096
# /badge/<clave>/<firma de 8>-2.json (todo el proyecto) o /badge/<clave>/<firma>-2/<etiqueta>.json
# (hc/api/urls.py). Sin el -2, el badge de 3 estados.
BADGE_PATH = re.compile(r"/badge/[\w-]+/[\w-]{8}-2(?:/[^/\s]+)?\.json", re.ASCII)
# La URL entera, de ASCII visible: urlsplit quita tabuladores y saltos de línea antes de mirarla, y
# http.client no pide ni espacios ni lo que no es ASCII (una etiqueta así va con %: `<quoted:tag>`
# en hc/api/urls.py).
VISIBLE_ASCII = re.compile(r"[!-~]+")

# Lo que se sabe de un HTTP que no es 200, para la ayuda (hc/api/views.py y decorators.py).
HTTP_WHY = {
    404: " (la firma o la forma de la URL no valen)",
    429: " (demasiadas peticiones)",
}

Status = Literal["up", "down", "unknown"]
TEXT: dict[Status, str] = {"up": "● server", "down": "✕ server down", "unknown": "? server"}
NOT_A_BADGE = "su respuesta no es la de un badge."
ASKING = "consultando a Healthchecks.io…"
ABOUT = (
    "El estado del servidor que graba Hyperliquid, según el badge de Healthchecks.io de la "
    f"etiqueta de `{ENV}`: verde si todos sus checks están al día (o aún dentro de su margen), "
    "rojo si alguno está caído y gris si no se sabe. Lo pide el servidor del panel, nunca el "
    "navegador, y como mucho una vez por minuto. El aviso de verdad es el correo de "
    "Healthchecks.io: esto solo lo enseña."
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """No sigue ninguna redirección: un 3xx queda en HTTPError, sin pedir nada a otro sitio."""

    @override
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


class ServerHealth:
    """Pregunta por el badge `url` y recuerda la respuesta `ttl` segundos.

    Solo pide a `origin` (esquema y host, sin redirecciones) y solo URL de badge JSON de 2 estados;
    otra cualquiera da "no se sabe" sin pedir nada. Las pruebas le dan un `origin` local, un
    `timeout` corto y un `clock` propio. La URL no sale nunca: ni en lo que responde, ni en su
    repr, ni en los errores.
    """

    def __init__(
        self,
        url: str,
        origin: str = ORIGIN,
        ttl: float = TTL,
        timeout: float = TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._url = url.strip()
        self._origin = origin
        self._ttl = ttl
        self._timeout = timeout
        self._clock = clock
        self._lock = threading.Lock()
        self._cached: tuple[float, dict[str, str]] | None = None
        self._opener = urllib.request.build_opener(_NoRedirect())
        self._reading: threading.Thread | None = None

    @classmethod
    def from_env(cls, origin: str = ORIGIN, ttl: float = TTL) -> "ServerHealth | None":
        """Construye el de la variable ENV, o None si no está o está vacía."""
        url = os.environ.get(ENV, "").strip()
        return cls(url, origin=origin, ttl=ttl) if url else None

    @override
    def __repr__(self) -> str:
        return f"ServerHealth(origin={self._origin!r}, ttl={self._ttl})"

    def status(self) -> dict[str, str]:
        """Devuelve el estado (`up`, `down` o `unknown`), su texto para la barra y su ayuda.

        Con una respuesta de hace menos de `ttl` segundos, esa, sin pedir otra. Si ya hay una
        petición en curso, no la espera: devuelve lo último guardado o, si no hay nada, que se está
        consultando. Así un badge lento ocupa como mucho un hilo del servidor, y `timeout` segundos.
        """
        if not self._lock.acquire(blocking=False):
            return self._cached[1] if self._cached else _result(*_unknown(ASKING))
        try:
            if self._cached and self._clock() - self._cached[0] < self._ttl:
                return self._cached[1]
            result = _result(*self._check())
            self._cached = (self._clock(), result)
            return result
        finally:
            self._lock.release()

    def _allowed(self) -> bool:
        """Dice si la URL es la de un badge JSON de 2 estados en `origin`."""
        url = urlsplit(self._url)
        origin = urlsplit(self._origin)
        return (
            VISIBLE_ASCII.fullmatch(self._url) is not None
            and (url.scheme, url.netloc.lower()) == (origin.scheme, origin.netloc.lower())
            and not url.query
            and not url.fragment
            and BADGE_PATH.fullmatch(url.path) is not None
        )

    def _check(self) -> tuple[Status, str]:
        """Pide el badge y lo interpreta: el estado y lo que se sabe ahora, para la ayuda."""
        if not self._allowed():
            return _unknown(
                f"`{ENV}` no es la URL JSON de 2 estados de un badge de Healthchecks.io "
                "(`https://healthchecks.io/badge/…-2/<etiqueta>.json`)."
            )
        try:
            doc = self._fetch()
        except urllib.error.HTTPError as error:
            return _unknown(f"responde HTTP {error.code}{HTTP_WHY.get(error.code, '')}.")
        except (TimeoutError, urllib.error.URLError) as error:
            # El timeout al conectar llega envuelto en URLError; al leer, tal cual.
            reason = error.reason if isinstance(error, urllib.error.URLError) else error
            if isinstance(reason, TimeoutError):
                return _unknown(f"no responde en {self._timeout:g} s.")
            return _unknown("no se puede conectar con Healthchecks.io.")
        except ValueError:
            return _unknown(NOT_A_BADGE)
        # Nunca el mensaje del error, que podría llevar la URL: solo su tipo.
        except Exception as error:
            return _unknown(f"error inesperado ({type(error).__name__}).")
        return interpret(doc)

    def _fetch(self) -> object:
        """Pide el badge y devuelve su JSON, en `timeout` segundos para toda la petición.

        El timeout de urllib vale para cada operación del socket: un badge que gotea un byte cada
        poco no lo agota nunca. Por eso se pide en un hilo aparte y se le espera `timeout`; si no
        acaba, TimeoutError, y el hilo sigue solo hasta que acabe (`_reading` impide que se junten).
        Lanza ValueError si no es JSON o es demasiado.
        """
        if self._reading and self._reading.is_alive():
            raise TimeoutError
        answer: list[bytes] = []
        failure: list[BaseException] = []

        def read() -> None:
            try:
                answer.append(self._read(time.monotonic() + self._timeout))
            except BaseException as error:
                failure.append(error)

        self._reading = threading.Thread(target=read, name="healthchecks-badge", daemon=True)
        self._reading.start()
        self._reading.join(self._timeout)
        if failure:
            raise failure[0]
        if not answer:
            raise TimeoutError
        return json.loads(answer[0])

    def _read(self, deadline: float) -> bytes:
        """Pide el badge y lee su cuerpo, a trozos, hasta MAX_BYTES + 1 o hasta `deadline`."""
        request = urllib.request.Request(self._url, headers={"Accept": "application/json"})
        body = b""
        with self._opener.open(request, timeout=self._timeout) as response:
            while len(body) <= MAX_BYTES:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                chunk = response.read1(MAX_BYTES + 1 - len(body))
                if not chunk:
                    break
                body += chunk
        if len(body) > MAX_BYTES:
            raise ValueError("badge too long")
        return body


def interpret(doc: object) -> tuple[Status, str]:
    """Interpreta el JSON de un badge: el estado y lo que se sabe ahora, para la ayuda.

    `late` (el de 3 estados) cuenta como `up`; `total` 0, sin checks, como no saber.
    """
    if not isinstance(doc, dict):
        return _unknown(NOT_A_BADGE)
    status = doc.get("status")
    total = doc.get("total")
    down = doc.get("down")
    if type(total) is not int or total < 0 or status not in ("up", "late", "down"):
        return _unknown(NOT_A_BADGE)
    if total == 0:
        return _unknown(
            "la etiqueta no tiene ningún check. ¿Está bien escrita en la URL y puesta a los "
            "checks en Healthchecks.io?"
        )
    if status == "down":
        many = f"{down} de {total}" if type(down) is int and down > 0 else f"alguno de los {total}"
        return "down", f"Ahora: {many} checks caídos."
    return "up", f"Ahora: {total} check{'s' if total != 1 else ''}, al día."


def _result(status: Status, now: str) -> dict[str, str]:
    """Devuelve lo que responde /api/server: el estado, su texto y su ayuda con lo de ahora."""
    return {"status": status, "text": TEXT[status], "help": f"{ABOUT} {now}"}


def _unknown(why: str) -> tuple[Status, str]:
    """Devuelve `unknown` con el porqué, para la ayuda."""
    return "unknown", f"Ahora no se sabe: {why}"
