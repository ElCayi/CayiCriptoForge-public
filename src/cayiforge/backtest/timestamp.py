"""Sella la huella de una congelada con dos TSA públicas (RFC 3161) y comprueba sus sellos.

Un sello es la firma de un tercero de confianza (una TSA) que dice "esta huella existía a esta
hora": el testigo externo de que la config congelada existía antes que los datos con que la juzga
su incubación (docs/backtest.md). Se pide a DigiCert y a Sectigo con
`openssl ts`, y solo sale de la máquina el sha256 del archivo congelado.

    configs/frozen/<id>.<tsa>.tsr   la respuesta de cada TSA, tal cual, junto a la congelada

Se verifica sin red, contra la raíz de cada TSA fijada en `tsa_roots/` (no la del sistema: los
almacenes de raíces son para webs y Mozilla las retira a los 15 años) y a la hora del propio
sello, porque los certificados de la TSA caducan.
"""

import contextlib
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from cayiforge.backtest import trials
from cayiforge.data.bars import INTERVALS

ROOTS = Path(__file__).parent / "tsa_roots"
# Por http: la respuesta va firmada y la petición solo lleva la huella. La raíz de Sectigo es
# USERTrust RSA, no su "Time Stamping Root R46" propia: su sello nombra la R46 firmada por
# USERTrust, y con la R46 autofirmada openssl no casa la cadena ("ess cert id not found").
TSAS = {
    "digicert": "http://timestamp.digicert.com",
    "sectigo": "http://timestamp.sectigo.com",
}
# El comando que recupera una huérfana (`freeze.recover`).
RECOVER = "python -m cayiforge.backtest freeze --recover"
# Qué hacer con una congelada que no puede incubar y no es una huérfana. Solo vale mientras su
# incubación no haya arrancado (Inc-10 = a'): con su `start` apuntado, la prueba ya vio su
# incubación y `freeze` no la congela otra vez; el intento que no arrancó queda sellado en la
# nueva.
AGAIN = (
    "revert its commit and freeze its run again (a new id and new timestamps, so a later start), "
    "which works only while its incubation has not started"
)
# Y con su `start` ya apuntado: no hay otra tirada.
STARTED = (
    "its incubation already started, so its trial is not frozen again (only gaps that leave an "
    "incubation with no verdict (void) allow that): it stays without a verdict"
)
# Lo mismo, en lugar de "to incubate, AGAIN", cuando la negativa quizá se arregla (otra rama, un
# clon atrasado): `incubate.opened` no da por muerta una incubación sana (revisor del cierre de
# Inc-10, m-1).
STARTED_UNLESS = (
    "if that cannot be put right, it stays without a verdict: its incubation already started, so "
    "its trial is not frozen again"
)
TIMEOUT = 20  # segundos por TSA, en total
MAX_REPLY = 64 * 1024  # las de verdad pesan ~6 KB
# Cuánto después del sello más tardío de una congelada puede llevar fecha un evento del registro
# entre la cabeza con que se juzgó y su evento `freeze`, este incluido (`backdated`). Lo legítimo:
# lo que otros carriles o el panel apuntan mientras `freeze` sella, con fecha de antes del sello,
# y el evento de `freeze`, segundos después (un commit sin hooks ni firma, y el candado del
# registro). Queda el desfase del reloj de esta máquina con el de la TSA: con NTP, menos de un
# segundo; sin él, minutos al cabo de semanas (y entonces `freeze` se niega antes de escribir,
# `freeze.recorded_late`). Diez minutos lo cubren con holgura, y con ellos quien eligiera viendo
# los datos no ve ni una barra entera de su incubación, que empieza en la siguiente al sello.
# Se queda con Inc-2 = b (revisor del paso 1, M-2): el injerto con fecha atrasada sube con un push
# normal, y el remoto (`pushed`) solo fija el orden del registro que esto mira.
LATE = pd.Timedelta(minutes=10)
# Inc-8 (Cayi, 2026-12-06: "a", la forma (ii)): la banda de una congelada queda comprometida (su
# cabecera, apuntada en `incubation.jsonl`) no más tarde de su `start` + BAND_LATE, antes de que el
# mercado de su incubación haya podido influirla. `freeze` la empieza en la misma orden, segundos
# después de sellar, así que el plazo es la red: para un corte antes de la cabecera, o un `--pull`
# que la invalida a medias. Aquí y no en `incubate`: `freeze` lo dice sin cargar la incubación.
# La cifra la fija Cayi con el revisor tras medir una ventana real en el ensayo del paso 5.
BAND_LATE = pd.Timedelta(hours=6)
CHUNK = 4096
# Inc-2 = b: la congelada incuba atada al remoto subido, y la URL va fija aquí.
# Ni una variable de entorno ni una opción de la línea de comandos la cambian: desviarla sería
# incubar contra otro "GitHub". Los tests pasan otro `remote` a `pushed`, desde Python.
REMOTE = "git@github.com:ElCayi/CayiCriptoForge.git"
REMOTE_TIMEOUT = 120  # segundos para `git ls-remote`, con el toque de la llave dentro
# Segundos que `ask`, ya muerto git, espera a que se cierre su salida: un descendiente que ignora
# SIGTERM y la heredó la tiene abierta (revisor del cierre de Inc-10, m-4).
KILLED_TIMEOUT = 5
MAIN, REGISTRY = "main", "registro"  # las dos ramas del remoto que se miran
SNAPSHOT_DIR = "trials"  # la carpeta del registro en una foto (scripts/snapshot-registry.sh)
# Lo que deja una negativa de `pushed`, al arrancar y en el veredicto que cierra. La ventana es
# fija, así que preguntar más tarde da el mismo veredicto.
NOTHING_STARTED = "nothing started"
NO_VERDICT = (
    "no verdict written: the incubation goes on, and its verdict does not change by asking later"
)

Request = Callable[[str, bytes], bytes]  # (url, petición DER) -> respuesta DER


@dataclass(frozen=True)
class Stamp:
    """Un sello válido: qué TSA lo firmó y la hora que pone."""

    tsa: str
    time: pd.Timestamp  # UTC


class NotPushed(ValueError):
    """La congelada no está en GitHub como hace falta para incubar, o no se pudo preguntar.

    `code`, el de la negativa que apunta `incubate` (`chain.REFUSALS`), por lo que pide (revisor
    de la tanda A, m-1): `not_pushed` (la foto o el push), `not_fetched` (un `git fetch`),
    `github_changed` (retocada o reescrita en GitHub), `registry_changed` (el registro de aquí no
    sale de la foto de GitHub), `no_terminal` (preguntar exige una terminal) o
    `github_unreachable` (no se pudo preguntar).
    """

    def __init__(self, reason: str, code: str = "not_pushed") -> None:
        """La negativa, con su motivo y su `code`."""
        super().__init__(reason)
        self.code = code


@dataclass(frozen=True)
class Heads:
    """Las cabezas de `main` y `registro` en GitHub, por su sha, como las dio `git ls-remote`."""

    main: str
    registro: str

    def to_dict(self) -> dict[str, str]:
        """Como van en los eventos `start` y `verdict` de la incubación."""
        return {MAIN: self.main, REGISTRY: self.registro}


@dataclass(frozen=True)
class Line:
    """Una línea de una cadena del registro que la foto de GitHub tiene que llevar ya."""

    log: str  # su archivo, en el directorio del registro (`trials.LOG`, `band.LOG`)
    what: str  # cómo se la nombra al negarse ("the band of <id>")
    sha256: str  # el de la línea, como lo calcula `trials.read`


@dataclass(frozen=True)
class Blob:
    """Un archivo del registro que la foto de GitHub tiene que llevar ya, con estos bytes."""

    path: str  # relativo al directorio del registro ("band-days/<id>.json")
    what: str  # cómo se le nombra al negarse ("the daily paths of the band of <id>")
    sha256: str  # el de sus bytes


@dataclass(frozen=True)
class Untied:
    """Por qué unas cabezas de GitHub no atan una congelada (A o B de `pushed`), y qué hacer."""

    why: str
    fix: str  # con su separador delante (". Push main…", ": try again"), o vacío
    code: str = "not_pushed"  # el de la negativa (`NotPushed.code`): lo que pide

    def __str__(self) -> str:
        """El motivo entero, como lo dice `pushed`."""
        return f"{self.why}{self.fix}"


@dataclass(frozen=True)
class Local:
    """Lo que `pushed` lee en local antes de preguntar: el checkout, su `freeze` y su línea."""

    repo: Path  # el checkout de la congelada
    commit: str  # el commit de su `freeze`
    own: Line  # la línea de su evento `freeze` en el registro


def openssl() -> str:
    """Busca el binario de openssl, que tiene que ser OpenSSL 3 o posterior.

    El de macOS es LibreSSL: pide y lee sellos, pero no verifica a una hora (`-attime`), así que
    ningún sello verificaría nunca.

    :raises SystemExit: si no está o no vale, con qué hacer.
    """
    path = shutil.which("openssl")
    if path is None:
        raise SystemExit(
            "openssl not found: the timestamps need it (it comes with `nix develop`; without Nix, "
            "install OpenSSL 3)"
        )
    try:
        version = run(path, "version").decode(errors="replace").strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(
            f"{path} version failed ({reason(exc)}): the timestamps need a working OpenSSL 3 or "
            "later (it comes with `nix develop`)"
        ) from exc
    found = re.match(r"OpenSSL (\d+)\.", version)
    if found is None or int(found[1]) < 3:
        raise SystemExit(
            f"{path} is {version or 'unknown'}, and the timestamps need OpenSSL 3 or later "
            "(LibreSSL cannot verify them): use `nix develop`, or on macOS `brew install "
            "openssl@3` and put it first in the PATH"
        )
    return path


def post_query(url: str, query: bytes) -> bytes:
    """Envía la petición `query` a la TSA de `url` y devuelve su respuesta, en `TIMEOUT` en total.

    En otro hilo, porque el `timeout` de urlopen cuenta por operación de socket y no cubre la
    resolución del nombre: una TSA rota que mandara la línea de estado o las cabeceras un byte cada
    pocos segundos tendría `freeze` esperando horas. Pasado el plazo, el hilo se abandona: es
    `daemon`, así que no retiene el proceso al salir, y si llega al cuerpo `read_reply` lo corta.

    :raises TimeoutError: si no acaba a tiempo.
    """
    deadline = time.monotonic() + TIMEOUT
    outcome: list[bytes | Exception] = []

    def send() -> None:
        try:
            outcome.append(send_query(url, query, deadline))
        except Exception as exc:  # noqa: BLE001 (se relanza abajo, en el hilo de `freeze`)
            outcome.append(exc)

    worker = threading.Thread(target=send, name=f"tsa {url}", daemon=True)
    worker.start()
    worker.join(TIMEOUT)
    if not outcome:
        raise TimeoutError(f"no complete reply within {TIMEOUT} s")
    if isinstance(outcome[0], Exception):
        raise outcome[0]
    return outcome[0]


def send_query(url: str, query: bytes, deadline: float) -> bytes:
    """Hace la petición HTTP de `post_query` y lee la respuesta antes de `deadline`."""
    request = urllib.request.Request(
        url, data=query, headers={"Content-Type": "application/timestamp-query"}
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310 (solo TSAS)
        return read_reply(response, deadline)


def read_reply(response: io.BufferedIOBase, deadline: float) -> bytes:
    """Lee la respuesta de una TSA por trozos, hasta `MAX_REPLY` + 1 bytes y antes de `deadline`.

    El `timeout` de urlopen cuenta por operación de socket: una TSA rota que mandara un byte cada
    pocos segundos tendría `freeze` esperando horas.

    :param deadline: el plazo, en `time.monotonic()`.
    :raises TimeoutError: si no acaba a tiempo.
    """
    reply = b""
    while len(reply) <= MAX_REPLY:
        if time.monotonic() > deadline:
            raise TimeoutError(f"no complete reply within {TIMEOUT} s")
        chunk = response.read1(min(CHUNK, MAX_REPLY + 1 - len(reply)))
        if not chunk:
            break
        reply += chunk
    return reply


def stamp_path(frozen: Path, tsa: str) -> Path:
    """Devuelve dónde va el sello de `tsa` para la congelada `frozen` (su .json)."""
    return frozen.with_name(f"{frozen.stem}.{tsa}.tsr")


def request(
    content: bytes, tsas: Iterable[str], post: Request | None = None
) -> tuple[dict[str, bytes], list[str]]:
    """Pide a cada TSA de `tsas` un sello del sha256 de `content`, y lo verifica.

    :param post: cómo se envía la petición; por defecto, `post_query` (los tests no salen a la
        red).
    :returns: la respuesta de cada TSA que dio un sello válido, y por qué falló cada una de las
        demás.
    :raises SystemExit: si openssl no puede escribir la petición, antes de pedir a ninguna TSA.
    """
    digest = sha256(content)
    try:
        query = run(openssl(), "ts", "-query", "-digest", digest, "-sha256", "-cert", "-no_nonce")
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(not_written(reason(exc))) from exc
    if not query:
        raise SystemExit(not_written("it wrote nothing"))
    replies, failures = {}, []
    for tsa in tsas:
        try:
            reply = (post or post_query)(TSAS[tsa], query)
            if len(reply) > MAX_REPLY:
                raise ValueError(f"a reply of more than {MAX_REPLY} bytes")
            verify(digest, reply, tsa)
        except (
            OSError, ValueError, http.client.HTTPException, subprocess.CalledProcessError
        ) as exc:  # fmt: skip
            failures.append(f"{tsa}: {reason(exc)}")
        else:
            replies[tsa] = reply
    return replies, failures


def not_written(why: str) -> str:
    """Dice que openssl no escribió la petición del sello, por qué y qué hacer."""
    return (
        f"openssl could not write the timestamp request ({why}), so no TSA was asked and nothing "
        "was stamped: check the openssl in the PATH (it comes with `nix develop`)"
    )


def stamps(frozen: Path) -> tuple[list[Stamp], list[str]]:
    """Comprueba los sellos guardados de la congelada `frozen` (su .json) tal como está ahora.

    :returns: los válidos, y por qué no vale cada uno de los demás (si el archivo cambió tras
        sellarlo, ninguno).
    """
    digest = sha256(frozen.read_bytes())
    valid, problems = [], []
    for tsa in TSAS:
        path = stamp_path(frozen, tsa)
        if not path.exists():
            continue
        try:
            valid.append(Stamp(tsa, verify(digest, path.read_bytes(), tsa)))
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            problems.append(f"{path.name} does not verify ({reason(exc)})")
    return valid, problems


def verify(digest: str, reply: bytes, tsa: str) -> pd.Timestamp:
    """Verifica que `reply` es un sello de `tsa` sobre `digest` y devuelve su hora.

    Contra la raíz fijada de esa TSA y a la hora del sello: la hora va dentro de lo firmado, así
    que leerla antes de verificar no deja colar otra.

    :raises ValueError: si la respuesta no trae una hora.
    :raises subprocess.CalledProcessError: si no verifica.
    """
    binary = openssl()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "reply.tsr"
        path.write_bytes(reply)
        text = run(binary, "ts", "-reply", "-in", str(path), "-text").decode(errors="replace")
        time = stamp_time(text)
        run(
            binary, "ts", "-verify", "-digest", digest, "-in", str(path),
            "-CAfile", str(ROOTS / f"{tsa}.pem"), "-attime", str(int(time.timestamp())),
        )  # fmt: skip
    return time


def stamp_time(text: str) -> pd.Timestamp:
    """Lee la hora del sello del texto de `openssl ts -reply -text` ("Nov 13 21:24:32 2026 GMT").

    :raises ValueError: si no la trae (una TSA que se negó no da sello).
    """
    found = re.search(r"^Time stamp: (\w+ +\d+ [\d:]+)(\.\d+)? (\d{4}) GMT$", text, re.MULTILINE)
    if found is None:
        status = re.search(r"^Status: (.*)$", text, re.MULTILINE)
        raise ValueError(f"no timestamp in the reply ({status[1] if status else 'unreadable'})")
    month_day_time, fraction, year = found.groups()
    return pd.Timestamp(f"{month_day_time}{fraction or ''} {year}", tz="UTC")


def first_bar(stamps: list[Stamp], bar: str) -> pd.Timestamp:
    """Calcula la primera barra de la incubación: la siguiente al último sello, por su cierre.

    Como el catálogo, que sella cada barra con su cierre: la incubación toma las barras con
    `ts_event >= first_bar(...)`. Con un sello a las 21:24:32 en 15m, la de 21:30 a 21:45 da
    21:45; la que cierra a las 21:30 empezó antes del sello. El sello más tardío:
    con dos, gana el que da peor resultado. Siempre la barra siguiente, también si el sello cae
    justo en una apertura.

    :param bar: el intervalo de la estrategia, como en INTERVALS ("15m", "4h").
    :raises ValueError: sin sellos.
    """
    if not stamps:
        raise ValueError("no valid stamp")
    delta = INTERVALS[bar].delta
    return max(s.time for s in stamps).floor(delta) + 2 * delta


def require(frozen: Path, registry: Path) -> list[Stamp]:
    """Devuelve los sellos válidos de la congelada `frozen`: la incubación no arranca sin uno.

    Lo de `registered` (el registro y los sellos) y, además, que está en git tal como la commiteó
    su `freeze` (`not_committed`): sin eso, quien fabricara a mano una congelada con su evento
    pasaría por una que pasó por `freeze`. Y que su evento se apuntó justo tras sellarla
    (`backdated`).

    :param registry: el directorio del registro de pruebas, el común.
    :raises SystemExit: si se niega, con por qué y qué hacer.
    """
    log = trials.read(registry)
    valid = registered(frozen, log)
    event = freeze_events(frozen, log)[0]
    if refused := not_committed(frozen, event) or backdated(frozen, log, event, valid):
        raise SystemExit(refused)
    return valid


def registered(frozen: Path, log: trials.Registry) -> list[Stamp]:
    """Devuelve los sellos válidos de la congelada `frozen` según el registro, sin mirar git.

    Se niega con más de un evento `freeze` de su id, casen o no con ella (`repeated`), si no la
    escribió `freeze` (`not_frozen`: la huérfana o el retoque), con sellos que no son los que
    escribió (`stamps_changed`) o con un sello guardado que no verifica: si fuera el más tardío,
    el inicio se adelantaría. Sin uno válido, también.

    :param log: el registro de pruebas, el común, ya leído.
    :raises SystemExit: si se niega, con por qué y qué hacer.
    """
    events, of_id = freeze_events(frozen, log), id_freezes(frozen.stem, log)
    if len(of_id) > 1:
        refused = repeated(frozen, len(of_id))
    elif not events:
        refused = not_frozen(frozen, log)
    else:
        refused = stamps_changed(frozen, events[0])
    if refused:
        raise SystemExit(refused)
    valid, problems = stamps(frozen)
    if problems:
        raise SystemExit(f"{'; '.join(problems)}: restore it from git")
    if not valid:
        raise SystemExit(f"{frozen.name} has no valid timestamp: restore its stamps from git")
    return valid


def not_committed(frozen: Path, event: dict) -> str | None:
    """Dice por qué la congelada `frozen` (su .json) no está en git como la dejó su `freeze`, si no.

    Su evento apunta `commit`, el que hizo `freeze` (`freeze.commit_files`). Tiene que estar en
    la historia de HEAD del checkout de `frozen` y ser el de `freeze` (`freeze_commit`: sobre el
    `commit` de su .json, solo con su .json y sus sellos, y sin commits posteriores que los
    toquen), y lo que hay en disco, byte a byte lo de ese commit, sin un sello de más ni de menos
    ni cambios sin commitear. Lo pesimista: si git falla o no se sabe, se niega.

    Ata la congelada al git local, no al remoto: quien fabrique a mano una congelada, su commit y
    su evento sigue pasando (docs/backtest.md, "Lo que no cubre").

    :param event: el suyo (`freeze_event`).
    :returns: el motivo para negarse, con qué hacer, o None.
    """
    look = f"Find out who made it before trusting it; to incubate, {AGAIN}"
    frozen = frozen.resolve()
    repo = checkout(frozen)
    if repo is None:
        return (
            f"{frozen.name} is not in a git checkout (or git failed there), and it can only "
            "incubate as its freeze committed it: use it from the checkout where it was frozen"
        )
    rel = str(frozen.relative_to(repo))
    commit = event.get("commit")
    if not isinstance(commit, str) or not trials.COMMIT.fullmatch(commit):
        return (
            f"the freeze of {frozen.stem} in the registry does not record the commit of its "
            f"freeze, which `freeze` always does: it was appended by hand. {look}"
        )
    short = commit[:12]
    # Un commit, no otro objeto con ese sha (un tag anotado lo nombraría también; revisor del
    # paso 1, m-5).
    found = trials.git_bytes(repo, "rev-parse", "--verify", "-q", f"{commit}^{{commit}}")
    if found is None or found.decode().strip() != commit:
        return (
            f"the commit of the freeze of {frozen.stem} ({short}) is not a commit in {repo}: this "
            f"clone lacks it (bring it with `git fetch`), or the event was appended by hand. {look}"
        )
    if trials.git_bytes(repo, "merge-base", "--is-ancestor", commit, "HEAD") is None:
        return (
            f"the commit of the freeze of {frozen.stem} ({short}) is not in the history of HEAD: "
            f"check out a branch that has it (`freeze` commits on main); if none does, it cannot "
            f"incubate. {look}"
        )
    shown = trials.git_bytes(repo, "show", f"{commit}:{rel}")
    if shown is None:
        return (
            f"git cannot show {rel} at the commit of its freeze ({short}): it is not there, or "
            f"git failed. {look}"
        )
    try:
        parent = json.loads(shown)["commit"]
    except (ValueError, KeyError, TypeError) as exc:  # ValueError: también UnicodeDecodeError
        return (
            f"{rel} cannot be read at the commit of its freeze ({short}; "
            f"{type(exc).__name__}), so that commit cannot be checked. {look}"
        )
    if not isinstance(parent, str):
        return f"{rel} at the commit of its freeze ({short}) does not say its commit. {look}"
    subject = f"the commit of the freeze of {frozen.stem}"
    if problem := freeze_commit(frozen, repo, commit, parent, subject):
        return f"{problem}. {look}"
    own = own_paths(frozen, repo)
    listed = trials.git_bytes(repo, "ls-tree", "-r", "--name-only", commit, "--", *own)
    status = trials.git_bytes(repo, "status", "--porcelain", "--untracked-files=all", "--", *own)
    if listed is None or status is None:
        return (
            f"git failed listing {frozen.stem} at {short} or in the tree, so it cannot be "
            "checked: try again, and if it keeps failing, look at `git status`"
        )
    committed = set(listed.decode().splitlines())
    restore = f"git restore --source=HEAD --staged --worktree -- {' '.join(sorted(committed))}"
    problems, changed = [], []
    for f in own:
        path = repo / f
        if f not in committed:
            if path.exists():
                problems.append(
                    f"{path.name} is not in the commit of its freeze ({short}): delete it, and "
                    "`git rm --cached` it if it was added"
                )
        elif not path.exists():
            changed.append(f"{path.name} is missing")
        elif path.read_bytes() != trials.git_bytes(repo, "cat-file", "blob", f"{commit}:{f}"):
            changed.append(f"{path.name} is not what its freeze committed ({short})")
    if changed:
        what = "it" if len(changed) == 1 else "them"
        problems.append(f"{'; '.join(changed)}: restore {what} with `{restore}`")
    if problems:
        return "; ".join(problems)
    if status.strip():
        changes = "; ".join(status.decode().splitlines())
        return f"{frozen.stem} has uncommitted changes ({changes}): undo them with `{restore}`"
    return None


def checkout(frozen: Path) -> Path | None:
    """Devuelve el checkout de git que contiene la congelada `frozen` (su .json, ya resuelto).

    :returns: su raíz, o None si no está en ninguno o git falla allí.
    """
    top = trials.git_bytes(frozen.parent, "rev-parse", "--show-toplevel")
    repo = Path(top.decode().strip()).resolve() if top else None
    return repo if repo is not None and frozen.is_relative_to(repo) else None


def freeze_commit(frozen: Path, repo: Path, commit: str, parent: str, subject: str) -> str | None:
    """Dice por qué `commit` no es el de `freeze` para la congelada `frozen` (su .json), si no.

    El de `freeze` (`freeze.commit_files`): un solo padre, `parent` (el `commit` que apunta su
    .json), solo añade su .json y sus sellos, y ningún commit posterior, hasta HEAD, los toca,
    tampoco dentro de una rama fusionada (revisor del paso 1, m-1). Lo miran `not_committed` y
    `freeze.orphan_commit`. Si git falla, no lo es (lo pesimista).

    :param repo: el checkout de `frozen`.
    :param subject: cómo se nombra `commit` en el motivo ("the commit that added …").
    :returns: el motivo, sin qué hacer (lo pone quien llama), o None.
    """
    rel = str(frozen.relative_to(repo))
    listed = trials.git_bytes(repo, "rev-list", "--parents", "-n", "1", commit)
    if [p.decode() for p in (listed or b"").split()[1:]] != [parent]:
        return (
            f"{subject} ({commit[:12]}) does not sit right on the commit it records "
            f"({parent[:12]}), so it may not be its freeze alone"
        )
    own = own_paths(frozen, repo)
    listed = trials.git_bytes(repo, "diff-tree", "--no-commit-id", "-r", "--name-status", commit)
    changes = (listed or b"").decode().splitlines()
    status = {f: s for s, f in (line.split("\t", 1) for line in changes if "\t" in line)}
    others = sorted(f for f, s in status.items() if s != "A" or f not in own)
    if listed is None or status.get(rel) != "A" or others:
        if others:
            what = f"also changes {', '.join(others)}"
        else:
            what = "cannot be listed" if listed is None else f"does not add {rel}"
        return f"{subject} ({commit[:12]}) {what}: it is not its freeze alone"
    touched = touched_later(frozen, repo, commit, "HEAD")
    if touched is None or touched:
        return (
            f"later commits touch {frozen.stem} ({', '.join(touched or []) or 'git log failed'}), "
            "so it is not as its freeze left it"
        )
    return None


def touched_later(frozen: Path, repo: Path, commit: str, tip: str) -> list[str] | None:
    """Lista los commits posteriores a `commit`, hasta `tip`, que tocan la congelada `frozen`.

    Su .json o sus sellos. Toda la historia, también dentro de una rama fusionada (una ida y
    vuelta allí no se ve con la simplificación de siempre), pero sin el merge de una rama vieja
    que no los toca. `freeze_commit` mira hasta HEAD; `pushed`, hasta el `main` de GitHub.

    :param tip: el extremo: HEAD, o el sha de un commit.
    :returns: sus sha abreviados, o None si git falla.
    """
    later = trials.git_bytes(
        repo, "log", "--full-history", "--simplify-merges", "--format=%h", f"{commit}..{tip}",
        "--", *own_paths(frozen, repo),
    )  # fmt: skip
    return None if later is None else later.decode().split()


def backdated(frozen: Path, log: trials.Registry, event: dict, valid: list[Stamp]) -> str | None:
    """Dice por qué la congelada `frozen` (su .json) parece sellada mucho antes de su evento, si no.

    La de fecha atrasada: sellada hace tiempo fuera de git, con su .json sobre el HEAD de
    entonces, y metida después con un merge sobre aquel commit y su evento a mano. Su sello ya no
    fecha la elección, que se hizo viendo su incubación (revisor del paso 1, M-2). `freeze` lee
    la cabeza del registro (`registry_head`, dentro de lo sellado) antes de sellar y apunta su
    evento justo después, así que ningún evento de la cadena entre los dos, el suyo incluido,
    lleva fecha de más de `LATE` tras su sello más tardío. Lo pesimista: con la cadena rota, sin
    esa cabeza antes de su evento o con una fecha que no se lee, se niega.

    El remoto (`pushed`, Inc-2 = b) no lo sustituye: el injerto sube con un push normal. Lo que
    hace es fijar en GitHub el orden que esto mira: quien rehaga la cadena con otras fechas solo
    pasa antes de la primera foto subida con eventos posteriores a su cabeza. Un registro quieto
    con un `at` falso en su evento no lo ve ninguno de los dos (docs/backtest.md, "Lo que no
    cubre").

    :param log: el registro de pruebas, el común, ya leído.
    :param event: su evento `freeze`, uno de `log.events`.
    :param valid: sus sellos válidos (`registered`).
    :returns: el motivo para negarse, con qué hacer, o None.
    """
    look = f"Find out who made it before trusting it; to incubate, {AGAIN}"
    if log.problems:
        return (
            f"the registry is not intact ({'; '.join(log.problems)}), so when the freeze of "
            f"{frozen.stem} was recorded cannot be checked: restore it whole (docs/backtest.md, "
            '"Su copia")'
        )
    position = next(n for n, e in enumerate(log.events) if e is event)
    try:
        head = json.loads(frozen.read_bytes())["registry_head"]
    except (OSError, ValueError, KeyError, TypeError):
        head = False
    if head is not None and (not isinstance(head, str) or head not in log.hashes[:position]):
        return (
            f"{frozen.name} does not record a head of the registry found before its freeze event "
            f"(`registry_head`), so when it was stamped cannot be set against when its freeze was "
            f"recorded. {look}"
        )
    start = log.hashes.index(head) + 1 if head is not None else 0
    latest = max(s.time for s in valid)
    found = late(log.events[start : position + 1], latest)
    if found is None:
        return None
    n, at = found
    return (
        f"line {start + n + 1} of the registry, between the head {frozen.stem} was judged with "
        f"and its freeze event, is dated {at}, more than {minutes(LATE)} after its latest stamp "
        f"({latest}): it looks stamped long before its freeze was recorded, chosen after "
        f"seeing its incubation. {look}"
    )


def late(events: list[dict], latest: pd.Timestamp) -> tuple[int, object] | None:
    """Busca el primer evento de `events` con fecha (`at`) de más de `LATE` tras `latest`.

    O con una fecha que no se lee (lo pesimista).

    :returns: su posición en `events` y su `at`, o None si no hay ninguno.
    """
    for n, e in enumerate(events):
        try:
            at = pd.Timestamp(e["at"])
            on_time = at.tzinfo is not None and at <= latest + LATE
        except (KeyError, TypeError, ValueError):
            on_time = False
        if not on_time:
            return n, e.get("at")
    return None


def minutes(delta: pd.Timedelta) -> str:
    """Escribe `delta` en minutos ("10 minutes")."""
    return f"{delta.total_seconds() / 60:g} minutes"


def pushed(
    frozen: Path,
    registry: Path,
    lines: Iterable[Line] = (),
    since: Heads | None = None,
    remote: str = REMOTE,
    files: Iterable[Blob] = (),
) -> Heads:
    """Comprueba que la congelada `frozen` (su .json) está subida a GitHub; da sus cabezas.

    Inc-2 = b: una congelada que solo existe en este PC no incuba. Después de
    `require`, que ya la dio por buena en local. Pregunta a GitHub por las cabezas de `main` y
    `registro` (`remote_heads`: un toque de la llave) y lo demás lo mira en el git local, donde
    el sha liga el contenido:

    - **A.** El commit de su `freeze` está en el `main` de GitHub, y ningún commit posterior,
      hasta él, toca su .json ni sus sellos (`touched_later`): tampoco uno hecho desde la web.
    - **B.** El registro empieza, byte a byte, por el de la foto de GitHub (`registro`), y esa
      foto ya lleva su evento `freeze` y cada línea de `lines`, en la misma posición y con el
      mismo sha256: rehacer la cadena desde ellas ya no pasa sin forzar la rama.
    - **C.** Con `since`: las cabezas de entonces están en la historia de las de ahora; si no,
      alguien reescribió la rama entre medias.

    Si GitHub tiene un commit que este clon no, no se adivina: se niega y pide el `git fetch`.
    Antes de preguntar, A y B con lo que este clon vio de GitHub (`tracked`): si ya fallan, se
    niega sin gastar el toque.

    :param registry: el directorio del registro de pruebas, el común.
    :param lines: las líneas de la cadena de la incubación que la foto tiene que llevar ya: la
        de su banda al arrancar, y también la de su `start` en el veredicto.
    :param since: las cabezas que se apuntaron al arrancar; con ellas, es el veredicto que cierra.
    :param files: los archivos del registro que esa foto también tiene que llevar, con su sha256:
        el camino diario de su banda (§3 del run 41), al arrancar y en el veredicto que cierra.
    :param remote: a quién se pregunta. Solo los tests pasan otro: la línea de comandos no lo
        expone.
    :returns: las cabezas de GitHub, para apuntarlas.
    :raises NotPushed: si se niega, con por qué y qué hacer.
    """
    frozen = frozen.resolve()
    frozen_id = frozen.stem
    outcome = NOTHING_STARTED if since is None else NO_VERDICT

    def refused(why: str, code: str = "not_pushed") -> NotPushed:
        return NotPushed(f"{why}\n{outcome}", code)

    here = local(frozen, registry)
    if here is None:
        raise refused(not_local(frozen), "frozen_checks")
    wanted, blobs = list(lines), list(files)
    # Lo que este clon vio de GitHub en su último push o fetch: si ya dice que no, se niega sin
    # gastar el toque en el despiste más común, la foto o el push olvidados (revisor del 4b, m-8).
    seen = tracked(here.repo)
    begun = since is not None
    if seen is not None and (problem := tied(frozen, registry, here, seen, wanted, begun, blobs)):
        raise refused(
            f"{problem} (seen here, in origin/main and origin/registro as this clone's last push "
            "or fetch left them: GitHub was not asked, and the key was not touched. If they are "
            "behind GitHub, `git fetch origin` and run it again)",
            problem.code,
        )
    asked = remote_heads(frozen_id, outcome, remote)
    found: dict[str, str] = {}
    for branch, sha in asked.items():
        if sha is None:
            raise refused(f"GitHub has no {branch} branch: push it and run it again")
        cloned = trials.git_bytes(here.repo, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}")
        if cloned is None or cloned.decode().strip() != sha:
            raise refused(
                f"GitHub's {branch} ({sha[:12]}) is not in this clone, so it cannot be checked "
                "here: bring it with `git fetch origin` and run it again",
                "not_fetched",
            )
        found[branch] = sha
    heads = Heads(found[MAIN], found[REGISTRY])
    # C antes que A: con `main` reescrito sin su commit, "push main" sería la receta equivocada.
    for branch, old in since.to_dict().items() if since else ():
        new = found[branch]
        if (
            not trials.COMMIT.fullmatch(old)
            or trials.git_bytes(here.repo, "merge-base", "--is-ancestor", old, new) is None
        ):
            raise refused(
                f"GitHub's {branch} was rewritten since {frozen_id} started incubating "
                f"({old[:12]} is not in {new[:12]}): find out who forced it before trusting "
                "anything. Forcing main or registro leaves every incubation under way without a "
                f"verdict, and {STARTED}",
                "github_changed",
            )
    if problem := tied(frozen, registry, here, heads, wanted, begun, blobs):
        raise refused(str(problem), problem.code)
    return heads


def tracked(repo: Path) -> Heads | None:
    """Las cabezas de GitHub que vio este clon en su último push o fetch, sin preguntarle.

    Las de `refs/remotes/origin/main` y `…/registro`, que `git push origin main registro`
    actualiza; None si falta alguna (un clon sin `origin`, o que nunca la trajo), y entonces
    `pushed` pregunta como siempre.
    """
    found = [
        trials.git_bytes(repo, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{b}^{{commit}}")
        for b in (MAIN, REGISTRY)
    ]
    if found[0] is None or found[1] is None:
        return None
    return Heads(found[0].decode().strip(), found[1].decode().strip())


def local(frozen: Path, registry: Path) -> Local | None:
    """Lee en local lo que `pushed` y `untied` necesitan de la congelada `frozen` (su .json).

    :param registry: el directorio del registro de pruebas, el común.
    :returns: su checkout, el commit de su `freeze` y la línea de su evento; None si el
        registro no cuadra, no tiene su evento (uno solo) o ese evento no dice un commit.
    """
    log = trials.read(registry)
    event = freeze_event(frozen, log)
    repo = checkout(frozen)
    commit = event.get("commit") if event else None
    if (
        log.problems
        or event is None
        or repo is None
        or not isinstance(commit, str)
        or not trials.COMMIT.fullmatch(commit)
    ):
        return None
    position = next(n for n, e in enumerate(log.events) if e is event)
    own = Line(trials.LOG, f"the freeze event of {frozen.stem}", log.hashes[position])
    return Local(repo, commit, own)


def not_local(frozen: Path) -> str:
    """El motivo cuando `local` no da nada: que pase antes lo de `require`."""
    return f"{frozen.name} does not pass the local checks that come first (`timestamp.require`)"


def untied(frozen: Path, registry: Path, heads: Heads, lines: Iterable[Line] = ()) -> Untied | None:
    """Dice por qué las cabezas `heads` no atan la congelada `frozen` (su .json), si no.

    A y B de `pushed`, solo en el git local, sin preguntar a nadie ni gastar un toque: con las
    cabezas que apuntó un `start`, en cada llamada de en medio (revisor del 4b, M-1: un `start`
    escrito a mano con unas cabezas viejas, de antes de subir la banda, arrancaría sin preguntar
    y dejaría C sin efecto), y con las de `origin` que dejó el último push, antes de preguntar.

    :param heads: las de `main` y `registro` que se miran; sus commits tienen que estar aquí.
    :param lines: las líneas de `incubation.jsonl` que la foto `heads.registro` tiene que llevar.
    """
    frozen = frozen.resolve()
    here = local(frozen, registry)
    if here is None:
        return Untied(not_local(frozen), "", "frozen_checks")
    return tied(frozen, registry, here, heads, list(lines), begun=True)


def tied(
    frozen: Path,
    registry: Path,
    here: Local,
    heads: Heads,
    lines: list[Line],
    begun: bool,
    files: list[Blob] | None = None,
) -> Untied | None:
    """A y B de `pushed` con las cabezas `heads`, ya leído lo local (`here`): el motivo, o None.

    :param begun: si su `start` ya está apuntado (el cierre, o una llamada de en medio): entonces
        un retoque no propone revertir y congelar otra vez (`AGAIN`), sino `STARTED`.
    :param files: los archivos que la foto `heads.registro` también lleva (`files_not_in_snapshot`).
    """
    frozen_id, commit = frozen.stem, here.commit
    if trials.git_bytes(here.repo, "merge-base", "--is-ancestor", commit, heads.main) is None:
        return Untied(
            f"{frozen_id} is not on GitHub: the commit of its freeze ({commit[:12]}) is not in "
            f"GitHub's main ({heads.main[:12]})",
            ". Push main (`git push origin main`) and run it again; it still starts at its "
            "stamp, so no data is lost",
        )
    touched = touched_later(frozen, here.repo, commit, heads.main)
    if touched is None or touched:
        return Untied(
            f"on GitHub, later commits touch {frozen_id} "
            f"({', '.join(touched or []) or 'git log failed'}): it is not there as its freeze "
            "left it",
            ". Find out who made it before trusting it; "
            + (STARTED if begun else f"to incubate, {AGAIN}"),
            "github_changed",
        )
    if problem := not_in_snapshot(here.repo, registry, heads.registro, [here.own, *lines]):
        return problem
    return files_not_in_snapshot(here.repo, heads.registro, files or [], begun)


def not_in_snapshot(repo: Path, registry: Path, snapshot: str, lines: list[Line]) -> Untied | None:
    """Dice por qué la foto `snapshot` del registro no ata las líneas `lines`, si no.

    La comprobación B de `pushed`. Por cada archivo de `lines`: el del registro empieza, byte a
    byte, por el de la foto (lo de `freeze.not_grown`, contra la foto de GitHub), y la foto lleva
    cada línea en la misma posición y con el mismo sha256. Una foto sin `incubation.jsonl` (las
    de antes de Inc-2, o de antes de la primera banda) es una que aún no lleva sus líneas.

    :param snapshot: el sha del commit de la foto (la cabeza de `registro` en GitHub).
    :returns: el motivo para negarse y qué hacer, o None.
    """
    at = f"registro at {snapshot[:12]}"
    for name in dict.fromkeys(line.log for line in lines):
        path = f"{SNAPSHOT_DIR}/{name}"
        listed = trials.git_bytes(repo, "ls-tree", "--name-only", snapshot, "--", path)
        saved = trials.git_bytes(repo, "cat-file", "blob", f"{snapshot}:{path}") if listed else b""
        if listed is None or saved is None:
            return Untied(
                f"git failed reading {path} in the registry snapshot on GitHub ({at})",
                ": try again",
                "failed",
            )
        if not listed.strip() and name == trials.LOG:
            return Untied(
                f"the registry snapshot on GitHub ({at}) has no {path}",
                ": it was not made by scripts/snapshot-registry.sh",
                "github_changed",
            )
        try:
            now = (registry / name).read_bytes()  # solo crece: leerlo sin candado vale
        except FileNotFoundError:
            now = b""
        if not now.startswith(saved):
            what = "the registry" if name == trials.LOG else name
            return Untied(
                f"{what} does not start with its snapshot on GitHub ({at})",
                ": it was edited, truncated or restored from an older copy. Restore it whole "
                '(docs/backtest.md, "Su copia")',
                "registry_changed",
            )
        ours, theirs = ([sha256(raw) for raw in data.splitlines()] for data in (now, saved))
        count = f"{len(theirs)} line{'' if len(theirs) == 1 else 's'}"
        has = count if listed.strip() else f"without {name}"
        for line in (line for line in lines if line.log == name):
            if line.sha256 not in ours:
                return Untied(
                    f"{line.what} is not in {registry / name}",
                    ": it was edited after it was read",
                    "registry_changed",
                )
            k = ours.index(line.sha256)
            if theirs[k : k + 1] != [line.sha256]:
                return Untied(
                    f"{line.what} (line {k + 1}) is not in the registry snapshot on GitHub ({at}, "
                    f"{has})",
                    ": take a snapshot (scripts/snapshot-registry.sh), push it (`git push origin "
                    "registro`) and run it again",
                )
    return None


def files_not_in_snapshot(
    repo: Path, snapshot: str, files: list[Blob], begun: bool
) -> Untied | None:
    """Dice por qué la foto `snapshot` del registro no lleva los archivos `files`, si no.

    Cada uno en `trials/<path>`, con su sha256. Sin él, falta la foto y el push; con otro, lo
    cambió alguien después (scripts/snapshot-registry.sh no deja cambiar ninguno).

    :param begun: si su `start` ya está apuntado: entonces no propone congelar otra vez.
    :returns: el motivo para negarse y qué hacer, o None.
    """
    at = f"registro at {snapshot[:12]}"
    for blob in files:
        path = f"{SNAPSHOT_DIR}/{blob.path}"
        listed = trials.git_bytes(repo, "ls-tree", "--name-only", snapshot, "--", path)
        saved = trials.git_bytes(repo, "cat-file", "blob", f"{snapshot}:{path}") if listed else b""
        if listed is None or saved is None:
            return Untied(
                f"git failed reading {path} in the registry snapshot on GitHub ({at})",
                ": try again",
                "failed",
            )
        if not listed.strip():
            return Untied(
                f"{blob.what} ({path}) is not in the registry snapshot on GitHub ({at})",
                ": take a snapshot (scripts/snapshot-registry.sh), push it (`git push origin "
                "registro`) and run it again",
            )
        if sha256(saved) != blob.sha256:
            return Untied(
                f"{blob.what} in the registry snapshot on GitHub ({at}) is not the one its "
                "band records (another sha256)",
                ". Find out who changed it before trusting anything; "
                + (STARTED if begun else f"to incubate, {AGAIN}"),
                "github_changed",
            )
    return None


def remote_heads(frozen_id: str, outcome: str, remote: str = REMOTE) -> dict[str, str | None]:
    """Pregunta al remoto por las cabezas de `main` y `registro`: `git ls-remote`, un toque.

    Una sola orden, una conexión. Fuera de todo repo (en un directorio temporal, sin subir a
    buscar uno) y sin la config global ni la del sistema: un `url.<x>.insteadOf` o un
    `core.sshCommand`, en `.git/config` o en la global, desviarían la URL fija a otro remoto;
    `trials.own_env` ya quita `GIT_SSH_COMMAND` y las demás `GIT_*`. La salida de error de git y
    de ssh no se captura: quien lo lanza ve en su terminal el "Confirm user presence" y sus
    fallos. Pasado `REMOTE_TIMEOUT`, se mata, y antes el ssh que lanzó (`ask`).

    La pregunta de verdad (a `REMOTE`) exige una terminal: un agente que lanzara `incubate` haría
    parpadear la llave sin que Cayi supiera qué autoriza (diseño de Inc-2, 8.2 = b).

    :param outcome: lo que deja la negativa (`NOTHING_STARTED` o `NO_VERDICT`).
    :returns: el sha de cada rama, por su nombre; None, la que el remoto no tiene.
    :raises NotPushed: sin terminal, o si git falla, tarda demasiado o contesta algo que no se lee.
    """
    if remote == REMOTE and not at_terminal():
        raise NotPushed(
            f"asking GitHub whether {frozen_id} is pushed needs a terminal, and stdin is not one: "
            f"run `python -m cayiforge.backtest incubate {frozen_id}` yourself in a terminal (a "
            f"tmux pane), where you see what the key blinks for\n{outcome}",
            "no_terminal",
        )
    refs = {f"refs/heads/{branch}": branch for branch in (MAIN, REGISTRY)}
    print(
        # La campana: tmux marca el panel aunque Cayi esté en otro (revisor del 4b, M-2).
        f"\aasking GitHub whether {frozen_id} is pushed: touch your key when it blinks",
        file=sys.stderr,
        flush=True,
    )
    failed = None
    heads: dict[str, str | None] = dict.fromkeys(refs.values())
    with tempfile.TemporaryDirectory() as outside:
        env = trials.own_env() | {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CEILING_DIRECTORIES": str(Path(outside).resolve().parent),
        }
        try:
            # Los patrones de ls-remote casan por la cola: abajo, solo el nombre exacto.
            code, out = ask(["git", "ls-remote", "--", remote, *refs], outside, env)
        except subprocess.TimeoutExpired:
            failed = f": timed out after {REMOTE_TIMEOUT} s"
        except OSError as exc:
            failed = f": {exc}"
        else:
            if code != 0:
                failed = ""
            for line in out.decode(errors="replace").splitlines():
                sha, _, ref = line.partition("\t")
                if ref not in refs:
                    continue
                if not trials.COMMIT.fullmatch(sha) or heads[refs[ref]] is not None:
                    failed = ": an answer that cannot be read"
                heads[refs[ref]] = sha
    if failed is not None:
        raise NotPushed(
            f"could not ask GitHub whether {frozen_id} is pushed (git ls-remote {remote} "
            f"failed{failed}): no network, or the key was not touched in time. {outcome}; run it "
            "again",
            "github_unreachable",
        )
    return heads


def ask(args: list[str], cwd: str, env: dict[str, str]) -> tuple[int, bytes]:
    """Lanza `args` (el `git ls-remote` de `remote_heads`) y espera, como mucho, `REMOTE_TIMEOUT`.

    Pasado el plazo, antes de matar a git manda SIGTERM a toda su descendencia (`descendants`),
    de las hojas hacia arriba: el ssh que espera el toque de la llave y, con una llave FIDO, el
    `ssh-sk-helper` que lanza ese ssh, que es quien la hace parpadear (un nieto de git). Matar
    solo a git, como hace `subprocess.run`, dejaba ese ssh vivo, la llave aún parpadeando y un
    reintento compitiendo con él (revisor del 4b, m-1); matar solo a sus hijos dejaba al helper
    (revisor de Inc-10).

    Sin sesión ni grupo de procesos propios, aunque `start_new_session` y `killpg` lo harían en
    una línea: en una sesión nueva ssh se queda sin terminal de control y no puede pedir el PIN
    ni el toque por /dev/tty, y en un grupo que no está en primer plano (`process_group=0`)
    recibe SIGTTIN al leer de ella. Por eso se recorre /proc.

    Solo baja por lo que cuelga de git: si la firma pasa por el ssh-agent, su `ssh-sk-helper` es
    hijo del agente, no de git, y ni él ni el agente se tocan, así que la llave puede seguir
    parpadeando hasta que el agente se rinda (docs/backtest.md, "Lo que no cubre"). La salida de
    error no se captura: va a la terminal de quien lo lanza.

    Muerto git, espera a que se cierre su salida como mucho `KILLED_TIMEOUT`: un descendiente que
    ignora SIGTERM y la heredó la tendría abierta, y sin plazo `ask` esperaría a que acabe.

    :returns: su código de salida y su salida estándar.
    :raises subprocess.TimeoutExpired: pasado el plazo, ya muertos (o, si alguno ignora SIGTERM,
        avisado).
    """
    with subprocess.Popen(args, cwd=cwd, env=env, stdout=subprocess.PIPE) as proc:
        try:
            out, _ = proc.communicate(timeout=REMOTE_TIMEOUT)
        except subprocess.TimeoutExpired:
            for pid in descendants(proc.pid):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGTERM)
            proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.communicate(timeout=KILLED_TIMEOUT)
            raise
    return proc.returncode, out


def descendants(pid: int) -> list[int]:
    """Los descendientes del proceso `pid`, de las hojas hacia arriba: cada uno antes que su padre.

    Una foto de /proc en este momento (`children`); sin /proc, ninguno.
    """
    found: list[int] = []
    for child in children(pid):
        found += [*descendants(child), child]
    return found


def children(pid: int) -> list[int]:
    """Los hijos del proceso `pid`, de todos sus hilos (Linux: `/proc/<pid>/task/*/children`).

    Sin /proc, o si ya no existe, ninguno.
    """
    try:
        tasks = sorted(Path(f"/proc/{pid}/task").iterdir())
    except OSError:
        return []
    found: list[int] = []
    for task in tasks:
        try:
            listed = (task / "children").read_text()
        except OSError:
            continue
        found += [int(n) for n in listed.split() if int(n) not in found]
    return found


def at_terminal() -> bool:
    """Dice si la entrada de este proceso es una terminal: alguien delante, no un agente."""
    return os.isatty(0)


def latest_stamp(content: bytes, replies: dict[str, bytes]) -> pd.Timestamp:
    """Devuelve la hora del sello más tardío de `replies`, sellos de `content` ya verificados.

    :raises subprocess.CalledProcessError: si uno no verifica.
    """
    digest = sha256(content)
    return max(verify(digest, r, t) for t, r in replies.items())


def own_paths(frozen: Path, repo: Path) -> list[str]:
    """Lista, relativos a `repo` y en orden, el .json de la congelada `frozen` y sus sellos."""
    own = [frozen] + [stamp_path(frozen, t) for t in TSAS]
    return sorted(str(p.relative_to(repo)) for p in own)


def freeze_event(frozen: Path, registry: trials.Registry) -> dict | None:
    """Busca el evento `freeze` que escribió la congelada `frozen` (su .json) tal como está ahora.

    El primero que casa: `freeze` escribe uno solo, así que otro posterior lo apuntó alguien a
    mano, quizá con el sha256 de un sello sustituido por otro más tardío (`require` se niega con
    más de uno de su id, `repeated`).

    :returns: el evento, o None si no casa con ninguno.
    """
    return next(iter(freeze_events(frozen, registry)), None)


def freeze_events(frozen: Path, registry: trials.Registry) -> list[dict]:
    """Busca, en orden, los eventos `freeze` con el id y el sha256 de `frozen` tal como está.

    Su id es el nombre de su archivo (`<id>.json`), y `freeze` apunta en el registro el sha256 de
    lo que escribe.
    """
    digest = sha256(frozen.read_bytes())
    return [e for e in id_freezes(frozen.stem, registry) if e.get("sha256") == digest]


def repeated(frozen: Path, count: int) -> str:
    """Dice por qué se niega con una congelada (su .json) con `count` eventos `freeze` de su id.

    Con el sha256 que sea: `freeze` nunca escribe dos (`freeze.id_taken`), y una congelada
    repetida tras un `git revert` lleva otro id. El resto los añadió alguien a mano: uno con el
    sha256 de un sello sustituido por otro posterior retrasaría el inicio, y uno con el de un
    .json retocado, tras borrar la de verdad y añadirla otra vez con el mismo id, la suplantaría
    (revisor del paso 1, M-3).
    """
    return (
        f"the registry has {count} freezes of {frozen.stem}, and `freeze` writes only one: the "
        "others were appended by hand (one could vouch for a stamp replaced by a later one, or "
        f"for an edited file). Find out who added them before trusting it; to incubate, {AGAIN}"
    )


def id_freezes(frozen_id: str, registry: trials.Registry) -> list[dict]:
    """Busca, en orden, los eventos `freeze` de la congelada `frozen_id`, con el sha256 que sea."""
    return [e for e in registry.events if e["event"] == "freeze" and e.get("id") == frozen_id]


def not_frozen(frozen: Path, registry: trials.Registry) -> str:
    """Dice por qué se niega con una congelada (su .json) sin evento `freeze` que case con ella.

    Mirando el registro, distingue dos casos. Sin ningún evento con su id, es una
    huérfana (`orphan`). Con un evento de su id y otro sha256, un retoque: se retocó después de
    congelarla, y lo que vale es lo que guarda git.
    """
    if not id_freezes(frozen.stem, registry):
        return orphan(frozen)
    return (
        f"{frozen.name} is not what `freeze` wrote: the registry has a freeze of {frozen.stem} "
        "with another sha256 (edited after freezing). Restore it from git"
    )


def orphan(frozen: Path) -> str:
    """Dice qué es una congelada (su .json) sin ningún evento `freeze` con su id, y qué hacer.

    Un `freeze` cortado entre su commit y su evento, o una hecha a mano: su sello le daría un aval
    externo que no se ganó, porque prueba que existía, no que pasó por `freeze`. El evento no se
    apunta a mano: `RECOVER` comprueba que es una huérfana, revierte su commit y la
    congela otra vez (`freeze.recover`). Nunca se lanza solo: lo lanza Cayi.

    Un registro restaurado de una copia que perdió la cola parece lo mismo: su evento perdido se
    tomaría por una huérfana, y `RECOVER` revertiría una congelada legítima. Solo lo frena una
    foto que lo tenga (`freeze.not_grown`): antes, traer la de GitHub (revisor del paso 0, M-3).

    Si el nombre de su archivo no es un id (`trials.ID`), no la escribió `freeze`, y `RECOVER` se
    negaría: sin comando (revisor de Fn-1, m-4).
    """
    if not trials.ID.fullmatch(frozen.stem):
        return (
            f"{frozen.name} has no freeze event in the registry, and its file name is not an id "
            "(YYYYMMDD-HHMMSS-name-xxxx), so `freeze` did not write it: it was made by hand. Look "
            "at `git log` and revert its commit by hand"
        )
    return (
        f"{frozen.name} has no freeze event in the registry: a freeze cut between its commit and "
        f"its event, or made by hand (the event is never appended by hand). Run `{RECOVER} "
        f"{frozen.stem}`: it checks that it is such an orphan, reverts its commit and freezes the "
        "same run again with the same name and a new id (new timestamps, so a later start). If "
        "the registry (trials/) was restored from a copy, "
        "first fetch its snapshot from GitHub (`git fetch`): otherwise a lost event is taken "
        "for an orphan"
    )


def stamps_changed(frozen: Path, event: dict) -> str | None:
    """Dice por qué los sellos guardados de `frozen` no son los que escribió su `freeze`, si no.

    El evento `freeze` apunta el sha256 de cada sello (`stamps`). Uno sustituido a mano por otro
    posterior de una TSA fijada sobre la misma huella verificaría y retrasaría el inicio; uno
    quitado, si era el más tardío, lo adelantaría; uno añadido después lo fecharía otro testigo.
    Las congeladas de antes de apuntarlos no traen `stamps`, y se niegan (lo pesimista): no se
    distingue un sello sustituido del suyo. El 2026-11-29 el registro común no tenía ninguna.

    :param event: el suyo (`freeze_event`).
    :returns: el motivo para negarse, o None.
    """
    recorded = event.get("stamps")
    if not isinstance(recorded, dict):
        return (
            f"the freeze of {frozen.stem} in the registry does not record the sha256 of its "
            f"stamps (it was frozen before that rule), so a stamp replaced by hand cannot be told "
            f"apart: {AGAIN}"
        )
    problems = [
        f"the registry records a stamp of {tsa}, which is no longer a pinned TSA: its stamp "
        "would not be checked, and without it the start could move earlier"
        for tsa in recorded
        if tsa not in TSAS
    ]
    for tsa in TSAS:
        path, wanted = stamp_path(frozen, tsa), recorded.get(tsa)
        if not path.exists():
            if wanted is not None:
                problems.append(f"{path.name} is missing: restore it from git")
            continue
        if wanted is None:
            problems.append(f"{path.name} was not written by `freeze`: remove it")
            continue
        try:
            same = sha256(path.read_bytes()) == wanted
        except OSError:
            same = False
        if not same:
            problems.append(
                f"{path.name} is not the stamp `freeze` wrote (its sha256 is not the one in the "
                "registry): restore it from git"
            )
    return "; ".join(problems) or None


def sha256(content: bytes) -> str:
    """Calcula el sha256 de `content`, en hexadecimal: la huella que se sella."""
    return hashlib.sha256(content).hexdigest()


def run(*args: str) -> bytes:
    """Ejecuta openssl y devuelve su salida.

    :raises subprocess.CalledProcessError: si falla, con lo que dijo en `stderr`.
    """
    return subprocess.run(args, capture_output=True, check=True).stdout


def reason(exc: Exception) -> str:
    """Resume por qué falló una petición o una verificación, en una línea."""
    if isinstance(exc, http.client.HTTPException):
        return f"bad HTTP reply ({type(exc).__name__})"  # su texto es la línea recibida, tal cual
    if not isinstance(exc, subprocess.CalledProcessError):
        return str(exc) or type(exc).__name__
    errors = [
        line.split(":")
        for line in (exc.stderr or b"").decode(errors="replace").splitlines()
        if ":error:" in line
    ]
    if not errors:
        return f"openssl exited with {exc.returncode}"
    # id:error:código:biblioteca:función:motivo:archivo:línea[:detalle]
    fields = errors[-1]
    detail = ":".join(fields[8:]).strip()
    return detail.removeprefix("Verify error:") or ":".join(fields[5:6]).strip()
