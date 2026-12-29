"""Dónde está cada cosa en la carpeta de estado de las alarmas en vivo.

El único sitio del Python que lo dice: lo usan el vivo (`live`) y quien lee una copia
(`parity`). Los scripts del servidor (server/cayi-alarms) llevan las mismas rutas escritas, y un
test las compara. En el servidor la raíz y `outbox/` son de root, y cada carpeta de dentro, de un
solo usuario: root no trabaja nunca dentro de ellas (docs/servidor.md, "Las carpetas y quién
escribe dónde").

    <state>/live/                               del vivo:
    <state>/live/lock                           un ciclo cada vez (flock)
    <state>/live/active                         las alarmas activas en el último ciclo
    <state>/live/cursor/<alarm_sha256>          el cierre (ms) de la última vela evaluada
    <state>/live/since/<alarm_sha256>           los tramos vigilados: `on`/`off` y el cierre (ms)
    <state>/live/once/<alarm_sha256>            una alarma "una vez" que ya sonó
    <state>/live/engines/<engine_sha256>        el cierre (ms) de la primera vela que evaluó
    <state>/live/want/<instrumento>-<barra>     el startTime (ms) de la próxima petición
    <state>/live/tmp/                           donde se escriben los archivos antes de enlazarlos
    <state>/live/last-cycle, .cycle-start       cómo acabó y cuándo empezó (record-cycle.sh)
    <state>/seen/<instrumento>/<barra>/<día>/   de quien pide las velas: lo que dio la API
    <state>/outbox/alarms/<id>.json             del vivo: los sobres; los lee el repartidor
    <state>/state/                              del repartidor: aquí no se toca
"""

from pathlib import Path

SOURCE = "alarms"  # el productor en la bandeja: outbox/alarms/


def live(state: Path) -> Path:
    """Devuelve la carpeta del vivo: todo lo suyo menos los sobres."""
    return state / "live"


def lock(state: Path) -> Path:
    """Devuelve el candado del ciclo."""
    return live(state) / "lock"


def active(state: Path) -> Path:
    """Devuelve el archivo con las alarmas activas en el último ciclo, una por línea."""
    return live(state) / "active"


def cursor(state: Path) -> Path:
    """Devuelve la carpeta de los cursores, uno por `alarm_sha256`."""
    return live(state) / "cursor"


def since(state: Path) -> Path:
    """Devuelve la carpeta de los tramos vigilados, un archivo por `alarm_sha256`."""
    return live(state) / "since"


def once(state: Path) -> Path:
    """Devuelve la carpeta de las marcas de "una vez", una por `alarm_sha256`."""
    return live(state) / "once"


def engines(state: Path) -> Path:
    """Devuelve la carpeta de los motores, un archivo por `engine_sha256`."""
    return live(state) / "engines"


def want(state: Path) -> Path:
    """Devuelve la carpeta de lo que hay que pedir, un archivo por par."""
    return live(state) / "want"


def tmp(state: Path) -> Path:
    """Devuelve la carpeta de los temporales.

    De aquí se enlazan (`link`) a la bandeja: tiene que estar en su mismo montaje
    (server/cayi-alarms/cayi-alarms.service).
    """
    return live(state) / "tmp"


def seen(state: Path) -> Path:
    """Devuelve la carpeta de las respuestas de la API."""
    return state / "seen"


def outbox(state: Path) -> Path:
    """Devuelve la bandeja de las alarmas."""
    return state / "outbox" / SOURCE
