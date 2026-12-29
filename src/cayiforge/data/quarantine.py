"""Lo que llega del servidor se trata como evidencia, y un fallo, como un incidente de seguridad.

La regla (nov-2026; docs/servidor.md, "Modelo de amenaza"):

- **Evidencia.** Cada tar que trae `--pull` se guarda entero y sin abrir, en solo lectura, en
  `data/raw/hyperliquid/pulls/<hora>-<sha256>.tar`, antes de mirarlo. Se guardan siempre los
  de un incidente y, de los demás, los últimos `KEEP_ACCEPTED` aceptados y el último incompleto
  (`prune`): de cada pull queda además su línea en `ledger.PULLS_LOG`, con el sha256 de cada
  archivo.
- **Incidente.** Si al limpiarlo aparece algo que un servidor sano no manda nunca (`Suspicious`
  en `recorded`, o velas que no cuadran con las oficiales), no se importa nada de ese tar y se
  avisa a lo grande de una posible manipulación del servidor.
- **Bloqueo.** Desde ese momento, ni `--pull` ni la ingesta usan nada grabado en el servidor
  hasta que una persona lo desbloquee a mano (`unblock`), que lo pide confirmado y lo anota en
  `incidents.log` junto con el bloqueo.
- **Revocación.** Un bloqueo no deshace lo que pulls anteriores, quizá ya manipulados, rellenaron
  en el catálogo: `revoke_since` quita los rellenos y aparta los archivos que trajeron los pulls
  desde una fecha, y nunca se vuelven a usar; las velas que cuadraron primero se pierden
  (`ledger.BURNS`).
- **Ignorar.** Si el incidente fue un tramo que no cuadra porque Hyperliquid corrigió una vela
  antes de que se cuadrara, `unblock` puede ignorar los archivos de ese tramo:
  por nombre y sha256, sacado de la evidencia (o de la copia del PC, si vino en un pull
  anterior de solo lo nuevo); ese contenido ya no se mira ni se usa, y el mismo
  nombre con otro es un incidente. Ignorar solo quita datos: las velas que esos archivos
  cuadraron primero se pierden, aunque otro archivo las cuadrara después (`ledger.BURNS`), y lo
  que dejan a la vista se cuadra como siempre.
"""

import getpass
import hashlib
import os
import re
import shutil
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import pandas as pd
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data import ledger, recorded, servers
from cayiforge.data.bars import INTERVALS
from cayiforge.data.catalog import remove_bars
from cayiforge.data.recorded import fsync_dir

PULLS = "pulls"
EVIDENCE_NAME = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{64}\.tar")  # como lo nombra store_pull
# Cada tar lleva todo lo grabado hasta entonces (unos 50 MB al año), y un servidor malicioso
# podría mandar 1 GB en cada pull: sin tope, pulls/ crecería sin medida.
KEEP_ACCEPTED = 10
# Un corte es normal; tantos seguidos, no: un servidor comprometido puede cortar a propósito
# para que nunca se compruebe nada.
INCOMPLETE_STREAK = 3
BLOCKED = "BLOCKED"  # su contenido dice por qué y dónde está la evidencia
LOG = "incidents.log"  # solo se añade: cada bloqueo y cada desbloqueo
UNBLOCK_WORD = "UNBLOCK"
IGNORE_WORD = "IGNORE"
REVOKED = "revoked"  # los archivos revocados, apartados de candles/ pero guardados
REVOKE_WORD = "REVOKE"


def store_pull(tar_path: Path, archive: Path, now: pd.Timestamp) -> Path:
    """Guarda `tar_path` entero en `archive/pulls/`, en solo lectura, sin abrirlo como tar.

    El nombre lleva la hora del PC y el sha256 del contenido; si ya hay uno con ese sha256, es el
    mismo tar y se devuelve ese.

    :returns: la ruta de la evidencia.
    """
    digest = hashlib.sha256()
    with open(tar_path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    sha = digest.hexdigest()
    pulls = archive / PULLS
    pulls.mkdir(parents=True, exist_ok=True)
    same = sorted(pulls.glob(f"*-{sha}.tar"))
    if same:
        return same[0]
    target = pulls / f"{now:%Y%m%dT%H%M%SZ}-{sha}.tar"
    tmp = pulls / f".{target.name}.{os.getpid()}.tmp"
    try:
        with open(tar_path, "rb") as src, open(tmp, "xb") as dst:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        tmp.chmod(0o444)
        os.link(tmp, target)  # nunca pisa otra evidencia
    finally:
        tmp.unlink(missing_ok=True)
    fsync_dir(pulls)
    return target


def prune(archive: Path, kinds: tuple[str, ...] = ("accepted", "incomplete")) -> list[Path]:
    """Borra de `pulls/` las evidencias que ya no se guardan; devuelve cuáles.

    Se guardan las de un incidente, las `KEEP_ACCEPTED` aceptadas más recientes, las
    `KEEP_ACCEPTED` aceptadas de antes de cada incidente (pueden decir cuándo empezó) y la
    incompleta más reciente, por su último pull (un tar idéntico a otro anterior es el mismo
    archivo). Solo se borran tars que acabaron como `kinds`; si el mismo tar acabó de varias
    formas, cuenta la más grave. Un tar sin línea en `ledger.PULLS_LOG` (un corte entre guardarlo
    y anotarlo) cuenta como incompleto, de la hora de su nombre; uno con otro nombre no se toca. El
    de un pull parado por una copia del PC (`pc_copy`) también cuenta como incompleto.
    Se llama con el pull en curso ya anotado, así que su tar siempre se queda.
    """
    rank = {"incomplete": 0, "accepted": 1, "incident": 2}
    outcome: dict[str, tuple[str, str]] = {}  # por tar: su peor final y su último pull
    accepted: list[str] = []  # los aceptados, del uso más viejo al más reciente
    keep: set[str] = set()
    for record in ledger.read(archive / ledger.PULLS_LOG):
        event, tar = record["event"], record.get("tar")
        event = "incomplete" if event == "pc_copy" else event
        if event not in rank or tar is None:
            continue
        previous = outcome.get(tar)
        worst = previous[0] if previous and rank[previous[0]] > rank[event] else event
        outcome[tar] = (worst, record["at"])
        if event == "accepted":
            accepted = [t for t in accepted if t != tar] + [tar]
        elif event == "incident":
            keep |= {tar, *accepted[-KEEP_ACCEPTED:]}
    tars = []
    for path in sorted((archive / PULLS).glob("*.tar")):
        if path.name in outcome:
            tars.append(path)
            continue
        try:  # una copia a mano o una fecha imposible no se tocan
            if not EVIDENCE_NAME.fullmatch(path.name):
                raise ValueError(path.name)
            at = f"{ledger.pull_time(path.name):{ledger.TIME_FORMAT}}"
        except ValueError:
            print(f"NOTE: {path} is not named like the evidence; left alone", file=sys.stderr)
            continue
        tars.append(path)
        outcome[path.name] = ("incomplete", at)
    for event, n in (("accepted", KEEP_ACCEPTED), ("incomplete", 1)):
        latest = sorted((at, tar) for tar, (e, at) in outcome.items() if e == event)[-n:]
        keep |= {tar for _, tar in latest}
    pruned = [p for p in tars if outcome[p.name][0] in kinds and p.name not in keep]
    for path in pruned:
        path.unlink()
    if pruned:
        fsync_dir(archive / PULLS)
    return pruned


def incomplete_streak(archive: Path) -> int:
    """Cuántos de los últimos pulls seguidos llegaron incompletos."""
    streak = 0
    for record in reversed(ledger.read(archive / ledger.PULLS_LOG)):
        if record["event"] == "incomplete":
            streak += 1
        elif record["event"] in ("accepted", "incident"):
            break
    return streak


def blocked(archive: Path) -> str | None:
    """Devuelve por qué está bloqueado lo grabado en el servidor, o None si no lo está."""
    marker = archive / BLOCKED
    return marker.read_text() if marker.exists() else None


def block(archive: Path, reason: str, evidence: Path, now: pd.Timestamp) -> None:
    """Bloquea lo grabado en el servidor por un incidente y lo anota en el registro."""
    text = f"{now:%Y-%m-%dT%H:%M:%SZ} BLOCKED: {reason}\n  evidence: {evidence}\n"
    archive.mkdir(parents=True, exist_ok=True)
    log(archive, text)
    tmp = archive / f".{BLOCKED}.{os.getpid()}.tmp"
    tmp.write_text(text)
    os.replace(tmp, archive / BLOCKED)
    fsync_dir(archive)


def unblock(
    archive: Path,
    now: pd.Timestamp,
    ask: Callable[[str], str] = input,
    ignore: Sequence[str] = (),
    catalog: ParquetDataCatalog | None = None,
    server: str = servers.SOUTH.name,
) -> bool:
    """Desbloquea a mano, tras enseñar el motivo y pedir confirmación y una nota.

    Con `ignore`, antes ignora esos archivos (`ignorable` dice cuáles se puede): enseña sus velas
    que no cuadraban, los anota en `ledger.PULLS_LOG` y en `LOG`, y quita del catálogo lo que se
    rellenó con ellos. Quita también lo que siga rellenado con archivos ya ignorados o revocados:
    solo queda si se cortó al ignorarlos o al revocarlos.

    :param catalog: el catálogo de donde quitarlo; hace falta si hay algo que quitar.
    :param server: de qué servidor es `archive`, para decirlo antes de confirmar.
    :returns: si se desbloqueó.
    """
    reason = blocked(archive)
    if reason is None:
        print(f"what {server} recorded is not blocked ({archive})")
        return False
    print(f"Server {server}: what it recorded ({archive}) is blocked since:\n{reason}")
    print("Unblock only after checking the server and the evidence (docs/servidor.md).")
    files = ignorable(archive, ignore) if ignore else []
    if files is None:
        print("still blocked")
        return False
    ignoring = {name for name, _, _, on_pc in files if on_pc}
    left = {name for name, _ in ledger.ignored(archive)} | ledger.revoked(archive)
    fills = ledger.fills_from(archive, ignoring | left)
    if fills and catalog is None:
        raise ValueError("taking out what files ignored or revoked filled in needs the catalog")
    if files:
        bars = sum(len(closes) for (_, name), closes in fills.items() if name in ignoring)
        print(f"Ignoring them takes out {bars} catalog bars filled in from them.")
    if leftover := sum(len(closes) for (_, name), closes in fills.items() if name not in ignoring):
        print(
            f"It also takes out {leftover} catalog bars still filled in from files ignored or "
            "revoked before (it was cut while taking them out)."
        )
    word = IGNORE_WORD if files else UNBLOCK_WORD
    action = f"ignore those files and unblock {server}" if files else f"unblock {server}"
    note = confirmed(
        ask, word, action, "What did you check, and why is it safe now? ", "still blocked"
    )
    if note is None:
        return False
    tar = (ledger.last_incident(archive) or {}).get("tar", "")
    stamp = f"{now:%Y-%m-%dT%H:%M:%SZ}"
    # Primero se anota: desde ahí, ni el cuadre ni la ingesta los miran aunque lo demás se corte,
    # y lo que dejen rellenado lo quita el siguiente `unblock` (sigue bloqueado hasta el final).
    for name, size, sha, _ in files:
        ledger.record_ignored(archive, now, name, size, sha, tar, note)
    if catalog is not None:
        unfill(catalog, archive, fills, now)
    for name, _, sha, _ in files:
        log(archive, f"{stamp} IGNORED by {getpass.getuser()} {name} (sha256 {sha}): {note}\n")
    log(archive, f"{stamp} UNBLOCKED by {getpass.getuser()}: {note}\n")
    (archive / BLOCKED).unlink()
    fsync_dir(archive)
    print(f"unblocked; recorded in {archive / LOG}")
    return True


def confirmed(
    ask: Callable[[str], str], word: str, action: str, question: str, refused: str
) -> str | None:
    """Pide escribir `word` para `action` y luego una nota, que es obligatoria.

    :param refused: lo que se dice si no se confirma ("nothing revoked").
    :returns: la nota, o None si no se escribe la palabra o la nota queda vacía.
    """
    if ask(f"Type {word} to {action}: ").strip() != word:
        print(refused)
        return None
    note = ask(question).strip()
    if not note:
        print(f"{refused}: a note is required")
        return None
    return note


def ignorable(archive: Path, paths: Sequence[str]) -> list[tuple[str, int, str, bool]] | None:
    """Comprueba que se pueden ignorar `paths` y enseña sus velas que no cuadraban.

    Solo los archivos de un tramo que no cuadró en el último incidente, tal como vienen en su
    evidencia o, si los trajo un pull anterior de solo lo nuevo (`delta`), en la copia del PC,
    con el sha256 de entonces (`brought_before`), y no si el PC ya tiene otro contenido con su
    nombre: eso no lo hace Hyperliquid.
    Tampoco si sus velas del tramo ya estaban fijadas con ese contenido: no son la causa (el
    incidente ya no las nombra, pero sí los anotados antes de que se distinguieran).

    :param paths: rutas que acaban en `candles/<intervalo>/<fin>.json.gz`.
    :returns: de cada uno, su nombre, su tamaño, su sha256 y si el PC tiene esa misma
        copia; o None, tras decir por qué, si alguno no se puede.
    """
    incident = ledger.last_incident(archive)
    named = (incident or {}).get("files", {})
    if not incident or not named:
        print(
            "the last incident was not candles that do not add up to the official ones, so "
            "there is nothing to ignore (docs/servidor.md)"
        )
        return None
    evidence = archive / PULLS / incident["tar"]
    pins = ledger.pinned(archive)
    found = []
    for path in paths:
        name = "/".join(Path(path).parts[-3:])
        data = recorded.member_data(evidence, name) if name in named else None
        if data is None and name in named:
            data = brought_before(archive, name)
            if data is None:
                return None
        if data is None:
            print(
                f"{path}: not one of the files whose candles did not add up in the last incident: "
                + ", ".join(sorted(named))
            )
            return None
        sha = recorded.sha256(data)
        copy = archive / name
        on_pc = copy.exists() and recorded.sha256(copy.read_bytes()) == sha
        if copy.exists() and not on_pc:
            print(
                f"{name}: this PC already has another content under that name, and the server "
                "never rewrites a file: that is not Hyperliquid's doing (docs/servidor.md)"
            )
            return None
        wanted = ledger.expand(named[name], ledger.step_of(name))
        if wanted & pins.get((name, sha), set()):
            print(
                f"{name}: its candles in that span were checked in an earlier pull with this same "
                "content; if Hyperliquid changed them, that alone is only a NOTE, so this file is "
                "not why the span did not add up"
            )
            return None
        interval = INTERVALS[name.split("/")[1]]
        print(f"{name} (sha256 {sha}), its candles in the span that did not add up:")
        for c in recorded.check_file(data, name, interval, recorded.end_time(name)):
            if c["t"] in wanted:
                opens = pd.Timestamp(c["t"], unit="ms", tz="UTC")
                print(f"  {opens:%Y-%m-%d %H:%M} UTC  {c['o']}/{c['h']}/{c['l']}/{c['c']} "
                      f"V{c['v']} n{c.get('n')}")  # fmt: skip
        found.append((name, len(data), sha, on_pc))
    return found


def brought_before(archive: Path, name: str) -> bytes | None:
    """Lee la copia del PC de `name`, que trajo un pull anterior y no viene en la evidencia.

    :returns: su contenido; o None, tras decirlo, si falta o ya no es el que se trajo.
    """
    copy = next((p for p in (archive / name, archive / REVOKED / name) if p.is_file()), None)
    data = copy.read_bytes() if copy else None
    if data is None or ledger.known(archive).get(name) != (len(data), recorded.sha256(data)):
        print(
            f"{name}: it came in an earlier pull, and this PC's copy "
            + ("is gone" if data is None else "is not the file that was brought")
            + ": restore it first (docs/datos.md)"
        )
        return None
    return data


def revoke_since(
    catalog: ParquetDataCatalog,
    archive: Path,
    since: pd.Timestamp,
    now: pd.Timestamp,
    ask: Callable[[str], str] = input,
    server: str = servers.SOUTH.name,
) -> bool:
    """Revoca lo traído por los pulls desde `since`, tras enseñarlo y pedir confirmación y nota.

    Quita del catálogo las barras rellenadas con esos archivos (si no las volvió a rellenar otro
    archivo después) y aparta los archivos a `revoked/`, en solo lectura; quedan anotados en
    `ledger.PULLS_LOG` y nunca se vuelven a importar ni a usar. Se puede repetir si se corta: lo
    hecho no se rehace.

    :param server: de qué servidor es `archive`, para decirlo antes de confirmar.
    :returns: si se revocó.
    """
    files = ledger.files_since(archive, since)
    fills = ledger.fills_from(archive, files)
    bars = sum(len(closes) for closes in fills.values())
    print(
        f"Server {server} ({archive}): its pulls since {since:%Y-%m-%d %H:%M} UTC brought "
        f"{len(files)} recorded files; "
        f"{bars} catalog bars were filled in from them."
    )
    if not files:
        return False
    action = f"remove those bars and set the files of {server} aside"
    note = confirmed(ask, REVOKE_WORD, action, "Why? ", "nothing revoked")
    if note is None:
        return False
    # Primero se anota: desde ahí, la ingesta ya no los usa aunque lo demás se corte.
    ledger.record_revoked(archive, now, since, files)
    unfill(catalog, archive, fills, now)
    for name in sorted(files):
        source, target = archive / name, archive / REVOKED / name
        if source.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            source.chmod(0o444)
            os.rename(source, target)
            fsync_dir(target.parent)
            fsync_dir(source.parent)
    log(
        archive,
        f"{now:%Y-%m-%dT%H:%M:%SZ} REVOKED by {getpass.getuser()} what pulls since "
        f"{since:%Y-%m-%d %H:%M} UTC brought ({len(files)} files, {bars} bars removed): {note}\n",
    )
    print(f"revoked; files set aside in {archive / REVOKED}, recorded in {archive / LOG}")
    return True


def unfill(
    catalog: ParquetDataCatalog,
    archive: Path,
    fills: dict[tuple[str, str], set[int]],
    now: pd.Timestamp,
) -> None:
    """Quita del catálogo las barras de `fills` (`ledger.fills_from`) y lo anota."""
    for (bar_type, name), closes in sorted(fills.items()):
        remove_bars(catalog, bar_type, {close * 1_000_000 for close in closes})
        ledger.record_unfilled(archive, now, bar_type, name, closes)


def log(archive: Path, text: str) -> None:
    """Añade `text` al registro de incidentes, con fsync."""
    with open(archive / LOG, "a") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
