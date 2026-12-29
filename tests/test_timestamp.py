"""El sello RFC 3161 de una congelada: pedirlo sin salir a la red, verificarlo y la hora de inicio.

Los sellos de `fixtures/stamp/` son de verdad: DigiCert y Sectigo sellaron a mano, el 2026-11-13,
el sha256 de su `frozen.json`.
"""

import contextlib
import http.client
import inspect
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from cayiforge.backtest import timestamp, trials

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="sin openssl")

FIXTURES = Path(__file__).parent / "fixtures" / "stamp"
# La de verdad: conftest la corta en cada test, y este módulo se importa antes, al recogerlos.
POST_QUERY = timestamp.post_query
STAMPED_AT = pd.Timestamp("2026-11-13 21:24:32", tz="UTC")  # la hora de los dos sellos


def serve(url: str, query: bytes) -> bytes:
    """Responde como la TSA de `url` con su sello de muestra, sin mirar la petición."""
    (tsa,) = [t for t, u in timestamp.TSAS.items() if u == url]
    return (FIXTURES / f"{tsa}.tsr").read_bytes()


class LocalTsa:
    """Una TSA de prueba, con su raíz propia, que sella al momento cualquier huella sin red.

    Para que `freeze`, que no congela sin sello, congele en los tests lo que calcula: los sellos de
    muestra solo casan con su `frozen.json`. Responde por las dos TSA, con la misma raíz.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.roots = path / "roots"
        self.roots.mkdir(parents=True)
        ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
        self.openssl(
            "req", "-x509", "-new", *ec, "-keyout", "ca.key", "-out", "ca.pem", "-days", "2",
            "-subj", "/CN=Test root", "-addext", "basicConstraints=critical,CA:true",
            "-addext", "keyUsage=critical,keyCertSign",
        )  # fmt: skip
        self.openssl("req", "-new", *ec, "-keyout", "tsa.key", "-out", "tsa.csr",
                     "-subj", "/CN=Test TSA")  # fmt: skip
        (path / "ext.cnf").write_text(
            "extendedKeyUsage=critical,timeStamping\nkeyUsage=critical,digitalSignature\n"
        )
        self.openssl(
            "x509", "-req", "-in", "tsa.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
            "-set_serial", "2", "-days", "2", "-extfile", "ext.cnf", "-out", "tsa.pem",
        )  # fmt: skip
        (path / "serial").write_text("01\n")
        (path / "tsa.cnf").write_text(
            f"[tsa]\ndefault_tsa = local\n[local]\nserial = {path}/serial\n"
            f"signer_cert = {path}/tsa.pem\nsigner_key = {path}/tsa.key\nsigner_digest = sha256\n"
            "default_policy = 1.2.3.4.1\ndigests = sha256\ness_cert_id_alg = sha256\n"
            "tsa_name = no\ness_cert_id_chain = no\n"
        )
        for tsa in timestamp.TSAS:
            shutil.copy(path / "ca.pem", self.roots / f"{tsa}.pem")

    def openssl(self, *args: str) -> bytes:
        """Ejecuta openssl en el directorio de la TSA y devuelve su salida."""
        return subprocess.run(
            ["openssl", *args], cwd=self.path, capture_output=True, check=True
        ).stdout

    def post(self, url: str, query: bytes) -> bytes:
        """Responde a la petición `query` con un sello de ahora, como `timestamp.post_query`."""
        (self.path / "query.tsq").write_bytes(query)
        return self.openssl("ts", "-reply", "-queryfile", "query.tsq", "-config", "tsa.cnf")


def frozen_copy(tmp_path: Path, tsas: list[str]) -> Path:
    """Copia la congelada de muestra a `tmp_path` con los sellos de `tsas`, y apunta su freeze.

    En el registro de los tests (el de conftest), como lo haría `freeze`.
    """
    frozen = tmp_path / "sample.json"
    shutil.copy(FIXTURES / "frozen.json", frozen)
    for tsa in tsas:
        shutil.copy(FIXTURES / f"{tsa}.tsr", timestamp.stamp_path(frozen, tsa))
    record_freeze(frozen, {t: (FIXTURES / f"{t}.tsr").read_bytes() for t in tsas})
    return frozen


def record_freeze(
    frozen: Path,
    stamps: dict[str, bytes] | None,
    commit: str | None = None,
    at: pd.Timestamp | None = None,
) -> None:
    """Apunta en el registro de los tests el evento `freeze` de `frozen` con sus sellos.

    Como `freeze`: el sha256 del archivo y el de cada sello. Con `stamps` None, sin ellos, como
    una congelada de antes de apuntarlos. Con `commit`, también el commit de su `freeze`. Con
    `at`, con esa fecha en vez de la de ahora, como quien lo apunta a mano.
    """
    event: dict = {"event": "freeze", "id": frozen.stem, "sha256": timestamp.sha256(
        frozen.read_bytes())}  # fmt: skip
    if stamps is not None:
        event["stamps"] = {t: timestamp.sha256(r) for t, r in stamps.items()}
    if commit is not None:
        event["commit"] = commit
    if at is not None:
        event["at"] = at.isoformat()
    trials.append(event)


# Las raíces fijadas, por su huella sha256, cotejada el 2026-11-13 en crt.sh y en el almacén de
# Mozilla: DigiCert Trusted Root G4 y USERTrust RSA Certification Authority (la de Sectigo).
ROOT_FINGERPRINTS = {
    "digicert": "552F7BDCF1A7AF9E6CE672017F4F12ABF77240C78E761AC203D1D9D20AC89988",
    "sectigo": "E793C9B02FD8AA13E21C31228ACCB08119643B749C898964B1746D46C3D4CBD2",
}


def test_the_pinned_roots_are_the_ones_checked() -> None:
    for tsa, fingerprint in ROOT_FINGERPRINTS.items():
        out = subprocess.run(
            ["openssl", "x509", "-in", str(timestamp.ROOTS / f"{tsa}.pem"), "-noout",
             "-fingerprint", "-sha256"],
            capture_output=True, text=True, check=True,
        ).stdout  # fmt: skip
        assert out.strip().split("=")[1].replace(":", "") == fingerprint
    assert sorted(p.stem for p in timestamp.ROOTS.iterdir()) == sorted(timestamp.TSAS)


def test_the_sample_stamps_verify_against_the_pinned_roots(tmp_path: Path) -> None:
    frozen = frozen_copy(tmp_path, ["digicert", "sectigo"])
    assert timestamp.stamp_path(frozen, "sectigo").name == "sample.sectigo.tsr"
    valid, problems = timestamp.stamps(frozen)
    assert problems == []
    assert valid == [timestamp.Stamp(t, STAMPED_AT) for t in ("digicert", "sectigo")]
    assert timestamp.registered(frozen, trials.read()) == valid


def test_a_changed_file_or_a_stamp_of_the_other_tsa_does_not_verify(tmp_path: Path) -> None:
    frozen = frozen_copy(tmp_path, ["digicert"])
    # El de Sectigo en el sitio del de DigiCert: no casa con la raíz de DigiCert.
    shutil.copy(FIXTURES / "sectigo.tsr", timestamp.stamp_path(frozen, "digicert"))
    valid, problems = timestamp.stamps(frozen)
    assert valid == []
    assert problems == [
        "sample.digicert.tsr does not verify (unable to get local issuer certificate)"
    ]

    # Con sus dos sellos y el archivo retocado: su evento sigue siendo el de arriba, el único.
    for tsa in timestamp.TSAS:
        shutil.copy(FIXTURES / f"{tsa}.tsr", timestamp.stamp_path(frozen, tsa))
    frozen.write_text(frozen.read_text().replace("test", "edited"))
    valid, problems = timestamp.stamps(frozen)
    assert valid == [] and all("message imprint mismatch" in p for p in problems)
    with pytest.raises(SystemExit, match="sample.json is not what `freeze` wrote"):
        timestamp.registered(frozen, trials.read())


def test_a_config_that_freeze_did_not_write_cannot_incubate(tmp_path: Path) -> None:
    # Hecha a mano, con sellos que verifican: el sello prueba que existía, no que pasó por `freeze`.
    frozen = tmp_path / "20261130-120000-handmade-ab12.json"  # como `freeze`, con su id
    shutil.copy(FIXTURES / "frozen.json", frozen)
    for tsa in timestamp.TSAS:
        shutil.copy(FIXTURES / f"{tsa}.tsr", timestamp.stamp_path(frozen, tsa))
    assert len(timestamp.stamps(frozen)[0]) == 2
    # Sin ningún evento con su id, como la huérfana de un `freeze` cortado: el mensaje da el
    # comando que la recupera, que no revierte nada si no es la de un commit de `freeze`.
    with pytest.raises(
        SystemExit, match=f"{frozen.name} has no freeze event in the registry: "
    ) as no_event:
        timestamp.registered(frozen, trials.read())
    # Y que un registro restaurado de una copia también pierde el evento (revisor del paso 0, M-3;
    # su test, revisor-b, m-9).
    assert str(no_event.value.code).endswith(
        "If the registry (trials/) was restored from a copy, first fetch its snapshot from GitHub "
        "(`git fetch`): otherwise a lost event is taken for an orphan"
    )
    # Con un evento de su id y otro sha256, un retoque: se restaura desde git (Fz = d).
    record_freeze(frozen, None)
    frozen.write_text(frozen.read_text().replace("test", "edited"))
    retouched = (
        f"{frozen.name} is not what `freeze` wrote: the registry has a freeze of {frozen.stem} "
        "with another sha256 .*Restore it from git"
    )
    with pytest.raises(SystemExit, match=retouched):
        timestamp.registered(frozen, trials.read())


def test_a_frozen_file_not_named_by_an_id_gets_no_recover_command(tmp_path: Path) -> None:
    # Revisor de Fn-1, m-4: `freeze` siempre escribe `<id>.json`; `--recover` se negaría.
    frozen = tmp_path / "handmade.json"
    shutil.copy(FIXTURES / "frozen.json", frozen)
    with pytest.raises(SystemExit) as no_event:
        timestamp.registered(frozen, trials.read())
    assert no_event.value.code == (
        "handmade.json has no freeze event in the registry, and its file name is not an id "
        "(YYYYMMDD-HHMMSS-name-xxxx), so `freeze` did not write it: it was made by hand. Look at "
        "`git log` and revert its commit by hand"
    )


def test_a_stored_stamp_that_does_not_verify_stops_the_incubation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Si el roto fuera el más tardío, seguir con el otro adelantaría el inicio. Los dos son los que
    # escribió `freeze`, pero la raíz de Sectigo ya no está en su .pem (quitada a mano: la vieja
    # nunca se quita, docs/backtest.md).
    frozen = frozen_copy(tmp_path, ["digicert", "sectigo"])
    roots = tmp_path / "roots"
    roots.mkdir()
    for tsa in timestamp.TSAS:
        shutil.copy(timestamp.ROOTS / "digicert.pem", roots / f"{tsa}.pem")
    monkeypatch.setattr(timestamp, "ROOTS", roots)
    with pytest.raises(SystemExit, match="sample.sectigo.tsr does not verify .*restore it"):
        timestamp.registered(frozen, trials.read())


def test_only_the_stamps_that_freeze_wrote_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Con una TSA de prueba fijada como las dos: así hay dos sellos válidos de la misma TSA sobre
    # la misma huella, el que escribió `freeze` y otro pedido después.
    tsa = LocalTsa(tmp_path / "tsa")
    monkeypatch.setattr(timestamp, "ROOTS", tsa.roots)
    frozen = tmp_path / "sample.json"
    shutil.copy(FIXTURES / "frozen.json", frozen)
    content = frozen.read_bytes()
    written, _ = timestamp.request(content, ["digicert"], tsa.post)
    later, _ = timestamp.request(content, timestamp.TSAS, tsa.post)
    digicert, sectigo = (timestamp.stamp_path(frozen, t) for t in timestamp.TSAS)
    digicert.write_bytes(written["digicert"])
    record_freeze(frozen, written)
    assert [s.tsa for s in timestamp.registered(frozen, trials.read())] == ["digicert"]

    # Sustituido por el posterior: verifica, y sin el sha256 del evento retrasaría el inicio.
    digicert.write_bytes(later["digicert"])
    assert [s.tsa for s in timestamp.stamps(frozen)[0]] == ["digicert"]
    with pytest.raises(SystemExit, match="sample.digicert.tsr is not the stamp `freeze` wrote"):
        timestamp.registered(frozen, trials.read())
    # Añadido después: otro testigo, que lo fecharía más tarde.
    digicert.write_bytes(written["digicert"])
    sectigo.write_bytes(later["sectigo"])
    assert len(timestamp.stamps(frozen)[0]) == 2
    with pytest.raises(SystemExit, match="sample.sectigo.tsr was not written by `freeze`: remove"):
        timestamp.registered(frozen, trials.read())
    # Quitado: otra congelada, con los dos apuntados; falta uno, y si era el más tardío el inicio
    # se adelantaría.
    other = tmp_path / "other.json"
    other.write_text(frozen.read_text().replace("test", "other"))
    both, _ = timestamp.request(other.read_bytes(), timestamp.TSAS, tsa.post)
    for t, reply in both.items():
        timestamp.stamp_path(other, t).write_bytes(reply)
    record_freeze(other, both)
    assert len(timestamp.registered(other, trials.read())) == 2
    timestamp.stamp_path(other, "sectigo").unlink()
    with pytest.raises(SystemExit, match="other.sectigo.tsr is missing: restore it from git"):
        timestamp.registered(other, trials.read())


def test_a_freeze_event_appended_by_hand_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # El ataque: sustituir el sello por otro posterior de la misma TSA sobre la misma huella y
    # apuntar a mano otro evento `freeze` con su sha256. La cadena del registro sigue íntegra y el
    # sello verifica: si contara el último evento, el inicio se retrasaría.
    tsa = LocalTsa(tmp_path / "tsa")
    monkeypatch.setattr(timestamp, "ROOTS", tsa.roots)
    frozen = tmp_path / "sample.json"
    shutil.copy(FIXTURES / "frozen.json", frozen)
    written, _ = timestamp.request(frozen.read_bytes(), ["digicert"], tsa.post)
    later, _ = timestamp.request(frozen.read_bytes(), ["digicert"], tsa.post)
    assert written != later
    stamp = timestamp.stamp_path(frozen, "digicert")
    stamp.write_bytes(written["digicert"])
    record_freeze(frozen, written)
    first = timestamp.freeze_event(frozen, trials.read())

    stamp.write_bytes(later["digicert"])
    record_freeze(frozen, later)
    with pytest.raises(
        SystemExit, match="has 2 freezes of sample, and `freeze` writes only one: .*by hand"
    ) as two:
        timestamp.registered(frozen, trials.read())
    # Con un id nuevo: ya no hace falta otro nombre (Fn-1; antes, revisor del paso 0, M-2).
    assert str(two.value.code).endswith(
        "to incubate, revert its commit and freeze its run again (a new id and new timestamps, "
        "so a later start), which works only while its incubation has not started"
    )
    registry = trials.read()
    assert len(timestamp.freeze_events(frozen, registry)) == 2
    assert timestamp.freeze_event(frozen, registry) == first  # el primero, el de `freeze`
    # Ni con el sello que escribió `freeze` de vuelta: con dos eventos, no se sabe cuál vale.
    stamp.write_bytes(written["digicert"])
    with pytest.raises(SystemExit, match="has 2 freezes of sample"):
        timestamp.registered(frozen, trials.read())


def test_a_freeze_without_the_sha256_of_its_stamps_is_refused(tmp_path: Path) -> None:
    fixtures = {t: (FIXTURES / f"{t}.tsr").read_bytes() for t in timestamp.TSAS}
    old, gone = tmp_path / "old.json", tmp_path / "gone.json"
    for frozen in (old, gone):
        shutil.copy(FIXTURES / "frozen.json", frozen)
        for t, reply in fixtures.items():
            timestamp.stamp_path(frozen, t).write_bytes(reply)
    # De antes de apuntarlos: no se distingue un sello sustituido del suyo, lo pesimista.
    record_freeze(old, None)
    with pytest.raises(
        SystemExit, match="does not record the sha256 of its stamps .*revert its"
    ) as unrecorded:
        timestamp.registered(old, trials.read())
    assert str(unrecorded.value.code).endswith(
        "revert its commit and freeze its run again (a new id and new timestamps, so a later "
        "start), which works only while its incubation has not started"
    )
    # Ni con un sello de una TSA que ya no está fijada: no se comprobaría.
    record_freeze(gone, {"gone": b"x", **fixtures})
    with pytest.raises(SystemExit, match="a stamp of gone, which is no longer a pinned TSA"):
        timestamp.registered(gone, trials.read())


def test_without_stamps_the_incubation_cannot_start(tmp_path: Path) -> None:
    frozen = frozen_copy(tmp_path, [])
    assert timestamp.stamps(frozen) == ([], [])
    with pytest.raises(SystemExit, match="sample.json has no valid timestamp: restore its stamps"):
        timestamp.registered(frozen, trials.read())


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Un repo de git con un commit, en la rama main, sin la config del usuario ni GIT_*."""
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    path = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    for key, value in (("user.name", "t"), ("user.email", "t@t")):
        git(path, "config", key, value)
    git(path, "commit", "-q", "--allow-empty", "-m", "init")
    return path


def git(repo: Path, *args: str) -> str:
    """Ejecuta git en `repo` y devuelve su salida."""
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                         check=True)  # fmt: skip
    return out.stdout.strip()


FROZEN_ID = "20261204-120000-sample-ab12"


def freeze_like(
    repo: Path,
    tsa: LocalTsa,
    *,
    also: str | None = None,
    on: str = "HEAD",
    event_commit: str | None = None,
    uncommitted: str | None = None,
    head: str | bool = True,
    meanwhile: int = 0,
    event_at: pd.Timestamp | None = None,
    content: bytes | None = None,
) -> Path:
    """Congela en `repo` como `freeze`: su .json, sus sellos, un commit con todo y su evento.

    Sin la candidata ni su juicio (eso es de test_freeze): solo lo que mira `timestamp.require`.
    El .json apunta el commit de `on` y la cabeza del registro, y el evento, el commit que se
    acaba de hacer.

    :param also: otro archivo, vacío, que entra en el mismo commit.
    :param event_commit: el commit que apunta el evento, en vez del suyo.
    :param uncommitted: un sello (su TSA) que se escribe y se apunta, pero no entra en el commit.
    :param head: la cabeza del registro que apunta el .json: True, la de ahora; False, ninguna.
    :param meanwhile: cuántos eventos apuntan otros (`note`) mientras sella, ahora.
    :param event_at: la fecha de su evento, en vez de la de ahora.
    :param content: lo que escribe en su .json, en vez del que escribiría `freeze`.
    :returns: su .json.
    """
    path = repo / "configs" / "frozen" / f"{FROZEN_ID}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    frozen: dict = {"name": "sample", "commit": git(repo, "rev-parse", on)}
    if head is not False:
        frozen["registry_head"] = trials.read().head if head is True else head
    content = content or (json.dumps(frozen) + "\n").encode()
    path.write_bytes(content)
    for _ in range(meanwhile):
        note()
    replies, failures = timestamp.request(content, timestamp.TSAS, tsa.post)
    assert failures == []
    for t, reply in replies.items():
        timestamp.stamp_path(path, t).write_bytes(reply)
    files = [path] + [timestamp.stamp_path(path, t) for t in replies if t != uncommitted]
    if also is not None:
        (repo / also).write_text("")
        files.append(repo / also)
    git(repo, "add", "--", *map(str, files))
    git(repo, "commit", "-q", "-m", f"congela {FROZEN_ID}")
    record_freeze(path, replies, event_commit or git(repo, "rev-parse", "HEAD"), event_at)
    return path


def note(at: pd.Timestamp | None = None) -> None:
    """Apunta en el registro de los tests un evento de otro (un run de otro carril), con `at`."""
    trials.append({"event": "note"} | ({"at": at.isoformat()} if at is not None else {}))


def north(path: Path, tsa: LocalTsa) -> None:
    """Retoca la congelada `path` y, a propósito, la sella otra vez y rehace su evento.

    Quien edita el registro a propósito: rehace la cadena con un evento que casa con lo
    retocado, en lugar del suyo, y apunta el commit del de verdad, así que el registro solo no
    lo ve (docs/backtest.md, "Lo que no cubre"). Con un segundo evento ya se negaría
    (`timestamp.repeated`).
    """
    log = trials.location() / trials.LOG
    registry = trials.read()
    (event,) = timestamp.id_freezes(path.stem, registry)
    path.write_text(path.read_text().replace("sample", "edited"))
    replies, _ = timestamp.request(path.read_bytes(), timestamp.TSAS, tsa.post)
    for t, reply in replies.items():
        timestamp.stamp_path(path, t).write_bytes(reply)
    log.unlink()
    for e in registry.events:
        if e is not event:
            trials.append({k: v for k, v in e.items() if k not in ("v", "prev")})
    record_freeze(path, replies, event["commit"])


def test_a_frozen_config_incubates_as_its_freeze_committed_it(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tsa = LocalTsa(tmp_path / "tsa")
    monkeypatch.setattr(timestamp, "ROOTS", tsa.roots)
    # Con lo que otros apuntan en el registro mientras sella, y algo después, ya incubando.
    path = freeze_like(git_repo, tsa, meanwhile=2)
    note(pd.Timestamp.now(tz="UTC") + pd.Timedelta(days=1))
    git(git_repo, "commit", "-q", "--allow-empty", "-m", "después")  # lo que no la toca, da igual
    assert [s.tsa for s in timestamp.require(path, trials.location())] == list(timestamp.TSAS)
    # Por cualquier ruta que llegue a ella, también relativa.
    monkeypatch.chdir(git_repo / "configs")
    relative = Path("frozen") / path.name
    assert len(timestamp.require(relative, trials.location())) == 2


@pytest.mark.parametrize(
    "case",
    [
        "edited", "edited-and-committed", "no-commit", "unknown-commit", "not-in-head",
        "with-other-files", "not-on-its-commit", "stamp-not-committed", "staged", "outside-git",
        "a-tag", "not-utf8", "commit-not-said",
    ],
)  # fmt: skip
def test_a_frozen_config_not_as_its_freeze_committed_it_cannot_incubate(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Lo que el registro solo no ve: quien edite a propósito la congelada y su evento (con sus
    # sellos, que verifican), o la cambie en git después. Lo pesimista: si no se sabe, se niega.
    tsa = LocalTsa(tmp_path / "tsa")
    monkeypatch.setattr(timestamp, "ROOTS", tsa.roots)
    name = f"{FROZEN_ID}.json"
    if case == "edited":
        path = freeze_like(git_repo, tsa)
        north(path, tsa)
        refused = f"{name} is not what its freeze committed ("
    elif case == "edited-and-committed":
        path = freeze_like(git_repo, tsa)
        north(path, tsa)
        git(git_repo, "commit", "-qam", "a mano")
        refused = f"later commits touch {FROZEN_ID} ("
    elif case == "no-commit":
        path = freeze_like(git_repo, tsa, event_commit="HEAD")
        refused = "does not record the commit of its freeze, which `freeze` always does"
    elif case == "unknown-commit":
        path = freeze_like(git_repo, tsa, event_commit="f" * 40)
        refused = f"the commit of the freeze of {FROZEN_ID} (ffffffffffff) is not a commit in "
    elif case == "not-in-head":
        # Congelada en otra rama, y sus archivos copiados a main, fuera de git.
        git(git_repo, "checkout", "-q", "-b", "side")
        path = freeze_like(git_repo, tsa)
        kept = {p: p.read_bytes() for p in path.parent.iterdir()}
        git(git_repo, "checkout", "-q", "main")
        path.parent.mkdir(parents=True)
        for p, content in kept.items():
            p.write_bytes(content)
        refused = "is not in the history of HEAD: check out a branch that has it"
    elif case == "with-other-files":
        path = freeze_like(git_repo, tsa, also="other.py")
        refused = "also changes other.py: it is not its freeze alone"
    elif case == "not-on-its-commit":
        # Su .json apunta un commit, y el de su `freeze` se sienta sobre otro.
        on = git(git_repo, "rev-parse", "HEAD")
        git(git_repo, "commit", "-q", "--allow-empty", "-m", "entre medias")
        path = freeze_like(git_repo, tsa, on=on)
        refused = f"does not sit right on the commit it records ({on[:12]})"
    elif case == "stamp-not-committed":
        path = freeze_like(git_repo, tsa, uncommitted="sectigo")
        refused = f"{FROZEN_ID}.sectigo.tsr is not in the commit of its freeze ("
    elif case == "staged":
        path = freeze_like(git_repo, tsa)
        git(git_repo, "rm", "-q", "--cached", str(timestamp.stamp_path(path, "sectigo")))
        refused = f"{FROZEN_ID} has uncommitted changes (D  configs/frozen/{FROZEN_ID}.sectigo"
    elif case == "a-tag":
        # El sha de un tag anotado del commit de `freeze` nombra ese commit, pero no lo es.
        head = freeze_like(git_repo, tsa)
        git(git_repo, "tag", "-a", "-m", "t", "v1")
        tag = git(git_repo, "rev-parse", "v1")
        (trials.location() / trials.LOG).unlink()
        record_freeze(head, {t: timestamp.stamp_path(head, t).read_bytes() for t in
                             timestamp.TSAS}, tag)  # fmt: skip
        path = head
        refused = f"the commit of the freeze of {FROZEN_ID} ({tag[:12]}) is not a commit in "
    elif case in ("not-utf8", "commit-not-said"):
        # Un .json que `freeze` no escribiría: sus bytes no son texto, o su `commit` no es uno.
        path = freeze_like(git_repo, tsa, content=b'{"commit": "\xf1"}\n' if case == "not-utf8"
                           else b'{"commit": 3}\n')  # fmt: skip
        rel = f"configs/frozen/{name}"
        refused = (
            f"{rel} cannot be read at the commit of its freeze ("
            if case == "not-utf8"
            else f"{rel} at the commit of its freeze ("
        )
    else:
        # Una copia fuera del checkout: sin git no se sabe, así que no.
        committed = freeze_like(git_repo, tsa)
        out = tmp_path / "out"
        out.mkdir()
        for p in committed.parent.iterdir():
            shutil.copy(p, out / p.name)
        path = out / committed.name
        refused = f"{name} is not in a git checkout (or git failed there)"
    assert len(timestamp.registered(path, trials.read())) == 2  # el registro solo, lo deja pasar
    with pytest.raises(SystemExit, match=re.escape(refused)):
        timestamp.require(path, trials.location())


@pytest.mark.parametrize(
    "case", ["grafted", "quiet", "no-head", "unknown-head", "broken-chain", "within-margin"]
)
def test_a_frozen_config_stamped_long_before_its_freeze_was_recorded_cannot_incubate(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Revisor del paso 1, M-2: sellada hace tiempo fuera de git, sobre el HEAD de entonces, y
    # metida meses después con un merge sobre aquel commit y su evento a mano. Git solo no lo ve,
    # ni el remoto (Inc-2 = b): sube con un push normal.
    tsa = LocalTsa(tmp_path / "tsa")
    monkeypatch.setattr(timestamp, "ROOTS", tsa.roots)
    note()  # lo de antes de juzgarla: la cabeza que apunta es esta línea
    later = pd.Timestamp.now(tz="UTC") + pd.Timedelta(days=90)  # "meses después"
    dated = "more than 10 minutes after its latest stamp ("
    if case == "grafted":
        old = git(git_repo, "rev-parse", "HEAD")
        frozen = {"name": "sample", "commit": old, "registry_head": trials.read().head}
        content = (json.dumps(frozen) + "\n").encode()
        replies, _ = timestamp.request(content, timestamp.TSAS, tsa.post)
        for i in range(3):  # pasan los meses: main avanza y el registro crece
            git(git_repo, "commit", "-q", "--allow-empty", "-m", f"trabajo {i}")
            note(later)
        git(git_repo, "checkout", "-q", "-b", "injerto", old)
        path = git_repo / "configs" / "frozen" / f"{FROZEN_ID}.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
        for t, reply in replies.items():
            timestamp.stamp_path(path, t).write_bytes(reply)
        git(git_repo, "add", "-A")
        git(git_repo, "commit", "-q", "-m", f"congela {FROZEN_ID}")
        grafted = git(git_repo, "rev-parse", "HEAD")
        git(git_repo, "checkout", "-q", "main")
        git(git_repo, "merge", "-q", "--no-ff", "-m", "Merge branch 'carril'", "injerto")
        record_freeze(path, replies, grafted, later)
        refused = f"line 2 of the registry, between the head {FROZEN_ID} was judged with and "
    elif case == "quiet":
        # Sin nada apuntado entre medias: lo delata la fecha de su propio evento.
        path = freeze_like(git_repo, tsa, event_at=later)
        refused = f"line 2 of the registry, between the head {FROZEN_ID} was judged with and "
    elif case == "no-head":
        path = freeze_like(git_repo, tsa, head=False)
        refused = f"{FROZEN_ID}.json does not record a head of the registry found before its "
    elif case == "unknown-head":
        path = freeze_like(git_repo, tsa, head="f" * 64)
        refused = f"{FROZEN_ID}.json does not record a head of the registry found before its "
    elif case == "broken-chain":
        path = freeze_like(git_repo, tsa)
        with (trials.location() / trials.LOG).open("ab") as log:
            log.write(b"not json\n")
        refused = "the registry is not intact (line 3 is not JSON), so when the freeze of "
    else:
        # Dentro del margen (un reloj algo adelantado, un commit lento): pasa.
        path = freeze_like(git_repo, tsa, event_at=pd.Timestamp.now(tz="UTC") + pd.Timedelta(
            minutes=5))  # fmt: skip
        assert len(timestamp.require(path, trials.location())) == 2
        return
    log = trials.read()
    assert len(timestamp.registered(path, log)) == 2  # el registro solo, lo deja pasar
    assert timestamp.not_committed(path, timestamp.freeze_events(path, log)[0]) is None  # y git
    with pytest.raises(SystemExit, match=re.escape(refused)) as caught:
        timestamp.require(path, trials.location())
    if case in ("grafted", "quiet"):
        assert dated in str(caught.value.code)


@pytest.mark.parametrize("which", ["json", "stamp"])
@pytest.mark.parametrize("main", ["still", "moved-on"])
def test_a_round_trip_inside_a_merged_branch_is_refused(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str, main: str
) -> None:
    # Revisor del paso 1, m-1: cambiarla y devolverla en una rama que se fusiona. Lo que queda
    # es lo de `freeze`, pero un commit posterior la tocó: se niega, como en la línea de HEAD.
    tsa = LocalTsa(tmp_path / "tsa")
    monkeypatch.setattr(timestamp, "ROOTS", tsa.roots)
    path = freeze_like(git_repo, tsa)
    target = path if which == "json" else timestamp.stamp_path(path, "sectigo")
    original = target.read_bytes()
    git(git_repo, "checkout", "-q", "-b", "side")
    target.write_bytes(original + b" ")
    git(git_repo, "commit", "-qam", "ida")
    target.write_bytes(original)
    git(git_repo, "commit", "-qam", "vuelta")
    git(git_repo, "checkout", "-q", "main")
    if main == "moved-on":
        git(git_repo, "commit", "-q", "--allow-empty", "-m", "main avanza")
    git(git_repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    with pytest.raises(SystemExit, match=f"later commits touch {FROZEN_ID} \\("):
        timestamp.require(path, trials.location())


def test_merging_an_older_branch_that_does_not_touch_it_is_fine(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Una rama de antes de congelarla, fusionada después: el merge no la toca. Con
    # `--full-history` a secas git lo listaría (su segundo padre no la tiene), un falso rechazo.
    tsa = LocalTsa(tmp_path / "tsa")
    monkeypatch.setattr(timestamp, "ROOTS", tsa.roots)
    git(git_repo, "checkout", "-q", "-b", "old")
    (git_repo / "other.py").write_text("x\n")
    git(git_repo, "add", "other.py")
    git(git_repo, "commit", "-q", "-m", "en la rama vieja")
    git(git_repo, "checkout", "-q", "main")
    path = freeze_like(git_repo, tsa)
    git(git_repo, "merge", "-q", "--no-ff", "-m", "merge old", "old")
    assert len(timestamp.require(path, trials.location())) == 2


def test_a_second_freeze_event_of_its_id_is_refused_whatever_its_sha256(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del paso 1, M-3: borrarla, añadirla otra vez retocada con el mismo id (un commit
    # que solo añade eso, sobre HEAD) y apuntarle otro evento. El registro solo veía el que casa.
    tsa = LocalTsa(tmp_path / "tsa")
    monkeypatch.setattr(timestamp, "ROOTS", tsa.roots)
    path = freeze_like(git_repo, tsa)
    git(git_repo, "rm", "-q", "-r", "configs/frozen")
    git(git_repo, "commit", "-q", "-m", "borra")
    content = (json.dumps({"name": "edited", "commit": git(git_repo, "rev-parse", "HEAD")})
               + "\n").encode()  # fmt: skip
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    replies, _ = timestamp.request(content, timestamp.TSAS, tsa.post)
    for t, reply in replies.items():
        timestamp.stamp_path(path, t).write_bytes(reply)
    git(git_repo, "add", "configs/frozen")
    git(git_repo, "commit", "-q", "-m", f"congela {FROZEN_ID}")
    record_freeze(path, replies, git(git_repo, "rev-parse", "HEAD"))
    log = trials.read()
    assert len(timestamp.freeze_events(path, log)) == 1  # solo casa el suyo
    assert timestamp.not_committed(path, timestamp.freeze_events(path, log)[0]) is None
    with pytest.raises(SystemExit, match=f"has 2 freezes of {FROZEN_ID}, and `freeze` writes"):
        timestamp.require(path, trials.location())


def test_git_replace_does_not_hide_the_commit_of_its_freeze(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del paso 1, M-3: `git replace` del commit de `freeze` por uno fabricado sobre el
    # mismo padre, con el .json retocado. Su evento sigue apuntando el de verdad, que podría
    # estar hasta en GitHub; git, sin GIT_NO_REPLACE_OBJECTS, enseñaría el fabricado.
    tsa = LocalTsa(tmp_path / "tsa")
    monkeypatch.setattr(timestamp, "ROOTS", tsa.roots)
    path = freeze_like(git_repo, tsa)
    real, parent = git(git_repo, "rev-parse", "HEAD"), git(git_repo, "rev-parse", "HEAD~1")
    git(git_repo, "checkout", "-q", "--detach", parent)
    content = (json.dumps({"name": "edited", "commit": parent}) + "\n").encode()
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    replies, _ = timestamp.request(content, timestamp.TSAS, tsa.post)
    for t, reply in replies.items():
        timestamp.stamp_path(path, t).write_bytes(reply)
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-q", "-m", f"congela {FROZEN_ID}")
    fake = git(git_repo, "rev-parse", "HEAD")
    git(git_repo, "checkout", "-q", "main")
    git(git_repo, "replace", real, fake)
    git(git_repo, "reset", "-q", "--hard")  # el árbol de main, visto a través del reemplazo
    assert json.loads(path.read_text())["name"] == "edited"
    # Su evento, con el sha256 de lo fabricado y el commit de verdad (el registro, rehecho).
    event = {"sha256": timestamp.sha256(content), "commit": real}
    refused = f"{FROZEN_ID}.json is not what its freeze committed ({real[:12]})"
    assert refused in str(timestamp.not_committed(path, event))
    # Lo que haría git con el reemplazo: pasar.
    own_env = trials.own_env
    monkeypatch.setattr(
        trials, "own_env", lambda: {k: v for k, v in own_env().items() if "REPLACE" not in k}
    )
    assert timestamp.not_committed(path, event) is None


def test_a_graft_does_not_put_the_commit_of_its_freeze_in_the_history(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Diseño de Inc-2: git sigue leyendo `.git/info/grafts` con GIT_NO_REPLACE_OBJECTS. Congelada
    # en otra rama, sus archivos copiados a main en un commit propio, y un graft que le da a ese
    # commit por padre el de su `freeze`: con el graft, git la ve en la historia de HEAD y sin
    # ningún commit posterior que la toque.
    tsa = LocalTsa(tmp_path / "tsa")
    monkeypatch.setattr(timestamp, "ROOTS", tsa.roots)
    git(git_repo, "checkout", "-q", "-b", "side")
    path = freeze_like(git_repo, tsa)
    real = git(git_repo, "rev-parse", "HEAD")
    git(git_repo, "checkout", "-q", "main")
    git(git_repo, "checkout", real, "--", str(path.parent))
    git(git_repo, "commit", "-q", "-m", "copia")
    copy = git(git_repo, "rev-parse", "HEAD")
    (git_repo / ".git" / "info").mkdir(exist_ok=True)
    (git_repo / ".git" / "info" / "grafts").write_text(f"{copy} {real}\n")
    refused = "is not in the history of HEAD: check out a branch that has it"
    with pytest.raises(SystemExit, match=re.escape(refused)):
        timestamp.require(path, trials.location())
    # Lo que haría git con el graft: pasar.
    own_env = trials.own_env
    monkeypatch.setattr(
        trials, "own_env", lambda: {k: v for k, v in own_env().items() if "GRAFT" not in k}
    )
    timestamp.require(path, trials.location())


def test_git_failing_refuses_the_incubation(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Lo pesimista: si git no contesta, no se sabe si está como la commiteó su `freeze`. Cada
    # llamada, una a una, por su número (revisor del paso 1, m-4): por el nombre de la orden solo
    # caía la primera de las que se repiten.
    tsa = LocalTsa(tmp_path / "tsa")
    monkeypatch.setattr(timestamp, "ROOTS", tsa.roots)
    path = freeze_like(git_repo, tsa)
    real = trials.git_bytes
    calls: list[tuple[str, ...]] = []

    def counting(repo: Path, *args: str) -> bytes | None:
        calls.append(args)
        return real(repo, *args)

    monkeypatch.setattr(trials, "git_bytes", counting)
    assert len(timestamp.require(path, trials.location())) == 2
    assert len(calls) >= 12 and calls[-1][:2] == ("cat-file", "blob")
    for failing in range(len(calls)):
        made: list[int] = []

        def broken(
            repo: Path, *args: str, failing: int = failing, made: list[int] = made
        ) -> bytes | None:
            made.append(1)
            return None if len(made) == failing + 1 else real(repo, *args)

        monkeypatch.setattr(trials, "git_bytes", broken)
        with pytest.raises(SystemExit):
            timestamp.require(path, trials.location())
    monkeypatch.setattr(trials, "git_bytes", real)
    assert len(timestamp.require(path, trials.location())) == 2


def test_what_each_refusal_says_to_do_gets_it_through(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del paso 1, m-3: un sello de más ya preparado quedaba "AD" tras borrarlo, y el
    # `git restore` que daba no lo incluye. Y uno que falta en disco (lo que el registro ya
    # frena), con su `git restore`, una sola vez.
    tsa = LocalTsa(tmp_path / "tsa")
    monkeypatch.setattr(timestamp, "ROOTS", tsa.roots)
    path = freeze_like(git_repo, tsa, uncommitted="sectigo")
    extra = timestamp.stamp_path(path, "sectigo")
    git(git_repo, "add", str(extra))
    (event,) = timestamp.id_freezes(path.stem, trials.read())
    refused = timestamp.not_committed(path, event)
    assert refused is not None and refused.endswith(
        f"{extra.name} is not in the commit of its freeze ({event['commit'][:12]}): delete it, and "
        "`git rm --cached` it if it was added"
    )
    extra.unlink()
    git(git_repo, "rm", "-q", "--cached", str(extra))
    assert timestamp.not_committed(path, event) is None

    for p in (path, timestamp.stamp_path(path, "digicert")):
        p.unlink()
    refused = timestamp.not_committed(path, event)
    assert refused is not None
    restore = re.fullmatch(
        f"{FROZEN_ID}.digicert.tsr is missing; {FROZEN_ID}.json is missing: restore them with "
        "`(git restore [^`]+)`",
        refused,
    )
    assert restore is not None
    git(git_repo, *restore[1].split()[1:])
    assert timestamp.not_committed(path, event) is None


def test_git_failing_to_show_its_file_is_blamed_on_git(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del paso 1, m-2: si `git show` falla, el motivo no culpa al JSON.
    tsa = LocalTsa(tmp_path / "tsa")
    monkeypatch.setattr(timestamp, "ROOTS", tsa.roots)
    path = freeze_like(git_repo, tsa)
    real = trials.git_bytes
    monkeypatch.setattr(
        trials, "git_bytes", lambda repo, *args: None if args[0] == "show" else real(repo, *args)
    )
    with pytest.raises(SystemExit, match=re.escape(
        f"git cannot show configs/frozen/{FROZEN_ID}.json at the commit of its freeze ("
    )):  # fmt: skip
        timestamp.require(path, trials.location())


def snapshot(repo: Path, registry: Path) -> str:
    """Hace en `repo` una foto del registro `registry`, en la rama `registro`; da su commit.

    Como scripts/snapshot-registry.sh, sin comprobar nada: `trials.jsonl` y, si los hay, la cadena
    de la incubación y el camino diario de cada banda, en `trials/`, sobre la foto anterior.
    """

    def plumbing(*args: str, data: bytes = b"") -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
        done = subprocess.run(["git", "-C", str(repo), *identity, *args], input=data,
                              capture_output=True, check=True)  # fmt: skip
        return done.stdout.decode().strip()

    entries = []
    for name in (trials.LOG, CHAIN):
        if name == trials.LOG or (registry / name).exists():
            content = (registry / name).read_bytes() if (registry / name).exists() else b""
            blob = plumbing("hash-object", "-w", "--stdin", data=content)
            entries.append(f"100644 blob {blob}\t{name}\n")
    # El camino diario de cada banda (§3), sin los temporales (empiezan por punto).
    days = [p for p in sorted((registry / BAND_DAYS).glob("*")) if not p.name.startswith(".")]
    if days:
        files = "".join(
            f"100644 blob {plumbing('hash-object', '-w', '--stdin', data=p.read_bytes())}\t"
            f"{p.name}\n"
            for p in days
        )
        entries.append(f"040000 tree {plumbing('mktree', data=files.encode())}\t{BAND_DAYS}\n")
    folder = plumbing("mktree", data="".join(entries).encode())
    tree = plumbing("mktree", data=f"040000 tree {folder}\t{timestamp.SNAPSHOT_DIR}\n".encode())
    branch = trials.SNAPSHOTS[0]
    parent = plumbing("for-each-ref", "--format=%(objectname)", branch)
    commit = plumbing("commit-tree", tree, *(["-p", parent] if parent else []), "-m", "foto")
    plumbing("update-ref", branch, commit)
    return commit


CHAIN = "incubation.jsonl"  # `band.LOG`, sin cargar aquí la banda y el runner
BAND_DAYS = "band-days"  # `band.BAND_DAYS`, igual


class GitHub:
    """El GitHub de juguete: un clon desnudo de `repo` en un temporal, que comparte sus objetos.

    Sin red, y sin fetch ni push: sus ramas se mueven con `update-ref` (diseño de Inc-2), y lo
    que el repo commitea después ya está en él por `objects/info/alternates`.
    """

    def __init__(self, repo: Path, path: Path) -> None:
        subprocess.run(["git", "clone", "-q", "--bare", "--shared", str(repo), str(path)],
                       check=True, capture_output=True)  # fmt: skip
        self.repo, self.path, self.url = repo, path, str(path)

    def set(self, branch: str, commit: str | None) -> None:
        """Mueve la rama `branch` del remoto a `commit`; con None, la borra."""
        ref = f"refs/heads/{branch}"
        git(self.path, "update-ref", *(["-d", ref] if commit is None else [ref, commit]))

    def push(self, registry: Path | None = None) -> timestamp.Heads:
        """Sube `main` y una foto nueva del registro, como el push de Cayi tras la foto."""
        snapshot(self.repo, registry or trials.location())
        heads = timestamp.Heads(git(self.repo, "rev-parse", "main"),
                                git(self.repo, "rev-parse", "registro"))  # fmt: skip
        self.set("main", heads.main)
        self.set("registro", heads.registro)
        return heads

    def only_here(self, parent: str) -> str:
        """Crea un commit sobre `parent` que solo existe en el remoto: hecho desde otro sitio."""
        tree = git(self.path, "rev-parse", f"{parent}^{{tree}}")
        identity = ["-c", "user.name=o", "-c", "user.email=o@o"]
        return git(self.path, *identity, "commit-tree", tree, "-p", parent, "-m", "desde la web")


class Frozen:
    """Una congelada como la deja `freeze` en un repo de juguete, y su GitHub de juguete."""

    def __init__(self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tsa = LocalTsa(tmp_path / "tsa")
        monkeypatch.setattr(timestamp, "ROOTS", self.tsa.roots)
        note()  # lo de antes de juzgarla
        self.repo = repo
        self.before = snapshot(repo, trials.location())  # la foto de antes de congelar
        self.path = freeze_like(repo, self.tsa)
        self.id = self.path.stem
        self.commit = git(repo, "rev-parse", "HEAD")
        self.github = GitHub(repo, tmp_path / "github.git")

    def pushed(
        self, lines: Iterable[timestamp.Line] = (), since: timestamp.Heads | None = None
    ) -> timestamp.Heads:
        """`timestamp.pushed` contra el GitHub de juguete."""
        return timestamp.pushed(self.path, trials.location(), lines, since, self.github.url)


@pytest.fixture
def frozen(git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Frozen:
    """Una congelada recién hecha, aún sin subir."""
    return Frozen(git_repo, tmp_path, monkeypatch)


def test_the_remote_is_github_and_nothing_else() -> None:
    # Inc-2 = b: la URL, fija en el código. Cambiarla es editar esta línea y esa, a la vista.
    assert timestamp.REMOTE == "git@github.com:ElCayi/CayiCriptoForge.git"
    assert inspect.signature(timestamp.pushed).parameters["remote"].default == timestamp.REMOTE
    assert inspect.signature(timestamp.remote_heads).parameters["remote"].default == (
        timestamp.REMOTE
    )


def test_a_pushed_frozen_config_passes_and_gives_the_heads_of_github(
    frozen: Frozen, capfd: pytest.CaptureFixture[str]
) -> None:
    heads = frozen.github.push()
    assert frozen.pushed() == heads
    assert capfd.readouterr().err == (
        f"\aasking GitHub whether {frozen.id} is pushed: touch your key when it blinks\n"
    )
    assert heads.to_dict() == {"main": heads.main, "registro": heads.registro}
    # Lo que viene después y no la toca da igual: main avanza aquí y en GitHub, y el registro
    # crece sin foto nueva.
    git(frozen.repo, "commit", "-q", "--allow-empty", "-m", "después")
    frozen.github.set("main", git(frozen.repo, "rev-parse", "HEAD"))
    note()
    assert frozen.pushed().main == git(frozen.repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "case",
    [
        "not-pushed", "main-not-here", "registro-not-here", "touched-later", "no-main",
        "no-registro", "event-not-in-snapshot", "registry-rebuilt", "snapshot-of-another-kind",
        "no-remote", "lookalike-branch",
    ],
)  # fmt: skip
def test_a_frozen_config_that_is_not_on_github_as_its_freeze_left_it_does_not_start(
    frozen: Frozen, tmp_path: Path, case: str
) -> None:
    github, remote = frozen.github, frozen.github.url
    heads = github.push()
    short = frozen.commit[:12]
    if case == "not-pushed":
        parent = git(frozen.repo, "rev-parse", f"{frozen.commit}~1")
        github.set("main", parent)
        refused = (
            f"{frozen.id} is not on GitHub: the commit of its freeze ({short}) is not in GitHub's "
            f"main ({parent[:12]}). Push main (`git push origin main`) and run it again; it still "
            "starts at its stamp, so no data is lost"
        )
    elif case in ("main-not-here", "registro-not-here"):
        branch = case.split("-")[0]
        other = github.only_here(heads.to_dict()[branch])
        github.set(branch, other)
        refused = (
            f"GitHub's {branch} ({other[:12]}) is not in this clone, so it cannot be checked "
            "here: bring it with `git fetch origin` and run it again"
        )
    elif case == "touched-later":
        # Un retoque subido después (desde la web, o desde otro clon) y ya traído: main local,
        # el que mira `require`, no lo tiene.
        git(frozen.repo, "checkout", "-q", "-b", "web")
        stamp = timestamp.stamp_path(frozen.path, "sectigo")
        stamp.write_bytes(stamp.read_bytes() + b" ")
        git(frozen.repo, "commit", "-qam", "retoque")
        later = git(frozen.repo, "rev-parse", "HEAD")
        git(frozen.repo, "checkout", "-q", "main")
        github.set("main", later)
        assert len(timestamp.require(frozen.path, trials.location())) == 2
        refused = (
            f"on GitHub, later commits touch {frozen.id} ({later[:7]}): it is not there as its "
            "freeze left it. Find out who made it before trusting it; to incubate, revert its"
        )
    elif case in ("no-main", "no-registro"):
        branch = case.split("-")[1]
        github.set(branch, None)
        refused = f"GitHub has no {branch} branch: push it and run it again"
    elif case == "event-not-in-snapshot":
        github.set("registro", frozen.before)
        refused = (
            f"the freeze event of {frozen.id} (line 2) is not in the registry snapshot on GitHub "
            f"(registro at {frozen.before[:12]}, 1 line): take a snapshot "
            "(scripts/snapshot-registry.sh), push it (`git push origin registro`) and run it again"
        )
    elif case == "registry-rebuilt":
        # La cadena, rehecha entera tras subir la foto: cuadra, pero ya no es la de GitHub.
        log = trials.location() / trials.LOG
        events = trials.read().events
        log.unlink()
        for e in events:
            trials.append({k: v for k, v in e.items() if k not in ("v", "prev", "at")})
        assert not trials.read().problems
        refused = (
            f"the registry does not start with its snapshot on GitHub (registro at "
            f"{heads.registro[:12]}): it was edited, truncated or restored from an older copy. "
            'Restore it whole (docs/backtest.md, "Su copia")'
        )
    elif case == "snapshot-of-another-kind":
        github.set("registro", heads.main)
        refused = (
            f"the registry snapshot on GitHub (registro at {heads.main[:12]}) has no "
            "trials/trials.jsonl: it was not made by scripts/snapshot-registry.sh"
        )
    elif case == "lookalike-branch":
        # Los patrones de ls-remote casan por la cola: una rama `x/refs/heads/main` no es main.
        git(github.path, "update-ref", "refs/heads/x/refs/heads/main", heads.main)
        assert frozen.pushed() == heads
        github.set("main", None)
        refused = "GitHub has no main branch: push it and run it again"
    else:
        remote = str(tmp_path / "nowhere.git")
        refused = (
            f"could not ask GitHub whether {frozen.id} is pushed (git ls-remote {remote} failed): "
            "no network, or the key was not touched in time. nothing started; run it again"
        )
    with pytest.raises(timestamp.NotPushed) as caught:
        timestamp.pushed(frozen.path, trials.location(), remote=remote)
    said = str(caught.value)
    assert refused in said and said.endswith("nothing started" if case != "no-remote" else "again")


def test_asking_github_gives_up_after_two_minutes(
    frozen: Frozen, monkeypatch: pytest.MonkeyPatch
) -> None:
    frozen.github.push()

    def slow(args: list[str], cwd: str, env: dict[str, str]) -> tuple[int, bytes]:
        raise subprocess.TimeoutExpired(args, timestamp.REMOTE_TIMEOUT)

    monkeypatch.setattr(timestamp, "ask", slow)
    with pytest.raises(timestamp.NotPushed, match=r"failed: timed out after 120 s\): no network"):
        frozen.pushed()


def test_past_its_time_the_ssh_that_git_launched_dies_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del 4b, m-1 (su sonda PE): pasado el plazo moría git, pero no el ssh que lanzó.
    # Sin red: un `ssh` falso (un script que duerme) es el único del PATH, y el host no existe.
    git_, bash, sleep = (shutil.which(tool) for tool in ("git", "bash", "sleep"))
    assert git_ and bash and sleep
    fake, log = tmp_path / "bin", tmp_path / "ssh.log"
    fake.mkdir()
    (fake / "ssh").write_text(f'#!{bash}\necho "$$ $*" >> "{log}"\nexec {sleep} 25\n')
    (fake / "ssh").chmod(0o755)
    real = Path(git_).resolve().parent
    assert not (real / "ssh").exists()
    monkeypatch.setenv("PATH", f"{fake}:{real}")
    monkeypatch.setattr(timestamp, "REMOTE_TIMEOUT", 2)
    with pytest.raises(timestamp.NotPushed, match=r"failed: timed out after 2 s\)"):
        timestamp.remote_heads("x", "nothing started", "git@host.invalid:nobody/nothing.git")
    ((pid, args),) = (line.split(" ", 1) for line in log.read_text().splitlines())
    assert "host.invalid" in args
    try:
        assert dies(int(pid))
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(pid), signal.SIGKILL)


def alive(pid: int) -> bool:
    """Dice si el proceso `pid` sigue vivo: un zombi ya está muerto, a falta de que lo recojan."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


def dies(pid: int, within: float = 5) -> bool:
    """Espera, como mucho `within` segundos, a que muera el proceso `pid`; dice si murió."""
    deadline = time.monotonic() + within
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not alive(pid)


def test_past_its_time_everything_under_git_dies_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de Inc-10: con una llave FIDO quien parpadea es el ssh-sk-helper, un nieto de git;
    # matar solo a sus hijos lo dejaba vivo. Sin red: el `ssh` falso lanza un nieto que duerme y
    # espera. Y si la firma pasa por el ssh-agent, su helper cuelga del agente, no de git: un
    # proceso que no desciende de git (aquí, uno del propio test) sigue vivo tras el plazo.
    git_, bash, sleep = (shutil.which(tool) for tool in ("git", "bash", "sleep"))
    assert git_ and bash and sleep
    fake, log = tmp_path / "bin", tmp_path / "ssh.log"
    fake.mkdir()
    (fake / "ssh").write_text(
        f'#!{bash}\n{sleep} 25 &\necho "helper $!" >> "{log}"\necho "ssh $$" >> "{log}"\nwait\n'
    )
    (fake / "ssh").chmod(0o755)
    real = Path(git_).resolve().parent
    assert not (real / "ssh").exists()
    monkeypatch.setenv("PATH", f"{fake}:{real}")
    monkeypatch.setattr(timestamp, "REMOTE_TIMEOUT", 2)
    with subprocess.Popen([sleep, "25"]) as agent:
        pids: dict[str, int] = {}
        try:
            with pytest.raises(timestamp.NotPushed, match=r"failed: timed out after 2 s\)"):
                timestamp.remote_heads("x", "nothing started", "git@host.invalid:nobody/n.git")
            pids = {k: int(v) for k, v in (line.split() for line in log.read_text().splitlines())}
            assert set(pids) == {"helper", "ssh"}
            assert dies(pids["helper"]) and dies(pids["ssh"])
            assert agent.poll() is None and alive(agent.pid)
        finally:
            for pid in [*pids.values(), agent.pid]:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)


def test_past_its_time_a_survivor_that_keeps_the_output_does_not_hold_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del cierre de Inc-10, m-4 (su sonda C1): un descendiente que ignora SIGTERM y heredó
    # la salida de git la tiene abierta; sin plazo tras matar a git, `ask` esperaba a que acabara
    # (15 s con un plazo de 2). Ahora espera, como mucho, KILLED_TIMEOUT.
    bash, sleep = shutil.which("bash"), shutil.which("sleep")
    assert bash and sleep
    log = tmp_path / "pids.log"
    script = f"{bash} -c 'trap \"\" TERM; echo deaf $$ >> {log}; exec {sleep} 15' & wait"
    monkeypatch.setattr(timestamp, "REMOTE_TIMEOUT", 2)
    monkeypatch.setattr(timestamp, "KILLED_TIMEOUT", 1)
    pids: list[int] = []
    try:
        began = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired) as caught:
            timestamp.ask([bash, "-c", script], str(tmp_path), dict(os.environ))
        took = time.monotonic() - began
        pids = [int(line.split()[1]) for line in log.read_text().splitlines()]
        assert len(pids) == 1 and alive(pids[0])  # sigue vivo: ignora SIGTERM
        assert caught.value.timeout == 2 and took < 6
    finally:
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def test_the_descendants_go_from_the_leaves_up(monkeypatch: pytest.MonkeyPatch) -> None:
    tree = {1: [2, 5], 2: [3, 4], 5: [6]}
    monkeypatch.setattr(timestamp, "children", lambda pid: tree.get(pid, []))
    assert timestamp.descendants(1) == [3, 4, 2, 6, 5]
    assert timestamp.descendants(7) == []


def test_what_this_clone_last_saw_of_github_refuses_without_asking(
    frozen: Frozen, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del 4b, m-8: la foto o el push olvidados, que `origin/*` ya dice sin red, no gastan
    # un toque. Sin `origin/*` (los demás tests), se pregunta como siempre.
    heads = frozen.github.push()
    asked: list[str] = []
    ask = timestamp.remote_heads

    def counting(frozen_id: str, outcome: str, remote: str) -> dict[str, str | None]:
        asked.append(remote)
        return ask(frozen_id, outcome, remote)

    monkeypatch.setattr(timestamp, "remote_heads", counting)
    origin = "refs/remotes/origin"
    git(frozen.repo, "update-ref", f"{origin}/main", git(frozen.repo, "rev-parse", "HEAD~1"))
    git(frozen.repo, "update-ref", f"{origin}/registro", frozen.before)
    with pytest.raises(timestamp.NotPushed) as caught:
        frozen.pushed()
    said = str(caught.value)
    assert said.startswith(f"{frozen.id} is not on GitHub: the commit of its freeze")
    assert "GitHub was not asked, and the key was not touched" in said and asked == []
    git(frozen.repo, "update-ref", f"{origin}/main", heads.main)  # main subida; la foto, no
    with pytest.raises(timestamp.NotPushed, match=f"the freeze event of {frozen.id} .line "):
        frozen.pushed()
    assert asked == []
    git(frozen.repo, "update-ref", f"{origin}/registro", heads.registro)
    assert frozen.pushed() == heads and len(asked) == 1
    # Con origin/* atrasados y GitHub al día, se niega igual: lo dice, con el `git fetch`.
    git(frozen.repo, "update-ref", f"{origin}/registro", frozen.before)
    with pytest.raises(timestamp.NotPushed, match="`git fetch origin` and run it again"):
        frozen.pushed()
    git(frozen.repo, "update-ref", "-d", f"{origin}/registro")  # sin ella, pregunta
    assert frozen.pushed() == heads and len(asked) == 2


def test_the_real_question_needs_a_terminal_and_asks_only_the_fixed_url(
    frozen: Frozen, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Diseño de Inc-2, 8.2 = b: sin terminal (un agente) no se pregunta, y la llave no parpadea.
    heads = frozen.github.push()
    popen = subprocess.Popen
    asked: list[tuple[list[str], dict[str, Any]]] = []
    lines = f"{heads.main}\trefs/heads/main\n{heads.registro}\trefs/heads/registro\n"

    class Answering:
        """El `git ls-remote` de juguete: contesta sin salir a la red, y apunta cómo se lanzó."""

        pid, returncode = 0, 0

        def __enter__(self) -> "Answering":
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def communicate(self, timeout: float) -> tuple[bytes, None]:
            asked[-1][1]["timeout"] = timeout
            return lines.encode(), None

    def answering(args: list[str], **kwargs: Any) -> Any:  # noqa: ANN401  (los de `Popen`)
        if args[:2] != ["git", "ls-remote"]:
            return popen(args, **kwargs)  # `subprocess.run` también pasa por aquí
        asked.append((args, kwargs | {"cwd_exists": Path(kwargs["cwd"]).is_dir()}))
        return Answering()

    monkeypatch.setattr(subprocess, "Popen", answering)
    monkeypatch.setenv("GIT_SSH_COMMAND", "elsewhere")
    monkeypatch.setenv("GIT_DIR", str(frozen.repo / ".git"))
    monkeypatch.setattr(timestamp, "at_terminal", lambda: False)
    with pytest.raises(timestamp.NotPushed, match="needs a terminal, and stdin is not one: run"):
        timestamp.pushed(frozen.path, trials.location())
    assert asked == []
    # En una terminal: una sola orden, a la URL fija, fuera de todo repo y sin la config de nadie.
    monkeypatch.setattr(timestamp, "at_terminal", lambda: True)
    assert timestamp.pushed(frozen.path, trials.location()) == heads
    ((args, kwargs),) = asked
    assert args == [
        "git", "ls-remote", "--", "git@github.com:ElCayi/CayiCriptoForge.git", "refs/heads/main",
        "refs/heads/registro",
    ]  # fmt: skip
    env, cwd = kwargs["env"], Path(kwargs["cwd"])
    assert kwargs["cwd_exists"] and not cwd.resolve().is_relative_to(frozen.repo)
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CEILING_DIRECTORIES"] == str(cwd.resolve().parent)
    assert env["GIT_GRAFT_FILE"] == os.devnull and not {"GIT_SSH_COMMAND", "GIT_DIR"} & set(env)
    # La salida de error de ssh, a la terminal de quien lo lanza; con su plazo.
    assert "stderr" not in kwargs and "capture_output" not in kwargs
    assert kwargs["stdout"] == subprocess.PIPE and kwargs["timeout"] == 120


def test_no_git_config_diverts_the_question_to_another_remote(
    frozen: Frozen, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Un `insteadOf` cambiaría la URL fija por otro remoto: en `.git/config` del repo, también
    # con el temporal dentro de él, y en la config global de quien lo lanza.
    heads = frozen.github.push()
    decoy = GitHub(frozen.repo, tmp_path / "decoy.git")
    decoy.set("main", git(frozen.repo, "rev-parse", f"{frozen.commit}~1"))
    key = f"url.{decoy.url}.insteadOf"
    asking = ["git", "ls-remote", frozen.github.url, "refs/heads/main"]

    def diverted(cwd: Path) -> bool:
        seen = subprocess.run(asking, cwd=cwd, capture_output=True, text=True, check=True).stdout
        return seen.split()[0] != heads.main

    git(frozen.repo, "config", key, frozen.github.url)
    inside = frozen.repo / "tmp"
    inside.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(inside))
    assert diverted(inside)  # lo que haría git sin aislar
    assert frozen.pushed() == heads
    git(frozen.repo, "config", "--unset", key)
    monkeypatch.setattr(tempfile, "tempdir", None)

    config = tmp_path / "gitconfig"
    config.write_text(f'[url "{decoy.url}"]\n\tinsteadOf = {frozen.github.url}\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    assert diverted(tmp_path)
    assert frozen.pushed() == heads


def test_a_graft_does_not_put_the_commit_of_its_freeze_in_the_main_of_github(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Como el graft de `require`: congelada en otra rama, copiada a main en un commit propio, y
    # un graft que le da a ese commit por padre el de su `freeze`. GitHub solo tiene la copia.
    git(git_repo, "checkout", "-q", "-b", "side")
    frozen = Frozen(git_repo, tmp_path, monkeypatch)
    git(git_repo, "checkout", "-q", "main")
    git(git_repo, "checkout", frozen.commit, "--", str(frozen.path.parent))
    git(git_repo, "commit", "-q", "-m", "copia")
    copy = git(git_repo, "rev-parse", "HEAD")
    (git_repo / ".git" / "info").mkdir(exist_ok=True)
    (git_repo / ".git" / "info" / "grafts").write_text(f"{copy} {frozen.commit}\n")
    frozen.github.push()
    with pytest.raises(timestamp.NotPushed, match=f"{frozen.id} is not on GitHub: the commit"):
        frozen.pushed()
    # Lo que haría git con el graft: pasar.
    own_env = trials.own_env
    monkeypatch.setattr(
        trials, "own_env", lambda: {k: v for k, v in own_env().items() if "GRAFT" not in k}
    )
    frozen.pushed()


@pytest.mark.parametrize("case", ["as-it-was", "main", "registro", "not-a-commit"])
def test_a_branch_of_github_rewritten_since_the_start_gives_no_verdict(
    frozen: Frozen, case: str
) -> None:
    # C, en el veredicto que cierra: las cabezas apuntadas al arrancar siguen en la historia.
    git(frozen.repo, "commit", "-q", "--allow-empty", "-m", "antes de arrancar")
    start = frozen.github.push()
    git(frozen.repo, "commit", "-q", "--allow-empty", "-m", "después")
    note()
    now = frozen.github.push()
    assert now.main != start.main and now.registro != start.registro
    identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
    if case == "as-it-was":
        assert frozen.pushed(since=start) == now
        return
    if case == "not-a-commit":
        # Unas cabezas retocadas en el `start` no llegan a git como una opción suya.
        start = timestamp.Heads("--all", start.registro)
        refused = "GitHub's main was rewritten since"
    elif case == "main":
        # Forzada, con su commit de `freeze` dentro: solo lo ve C.
        tree = git(frozen.repo, "rev-parse", f"{frozen.commit}^{{tree}}")
        forced = git(frozen.repo, *identity, "commit-tree", tree, "-p", frozen.commit, "-m", "f")
        frozen.github.set("main", forced)
        refused = (
            f"GitHub's main was rewritten since {frozen.id} started incubating "
            f"({start.main[:12]} is not in {forced[:12]}): find out who forced it before trusting"
        )
    else:
        # La misma foto, sin su historia: su contenido casa, y aun así se niega.
        tree = git(frozen.repo, "rev-parse", f"{now.registro}^{{tree}}")
        forced = git(frozen.repo, *identity, "commit-tree", tree, "-m", "f")
        frozen.github.set("registro", forced)
        refused = (
            f"GitHub's registro was rewritten since {frozen.id} started incubating "
            f"({start.registro[:12]} is not in {forced[:12]}): find out who forced it"
        )
    with pytest.raises(timestamp.NotPushed) as caught:
        frozen.pushed(since=start)
    assert refused in str(caught.value)
    # Y qué hacer (revisor del 4b, m-7): forzar una rama mata las incubaciones en curso.
    assert (
        "Forcing main or registro leaves every incubation under way without a verdict, and "
        f"{timestamp.STARTED}\n"
    ) in str(caught.value)
    # Lo que no ha arrancado sí se congela otra vez, y `AGAIN` dice que solo entonces (Inc-10).
    assert timestamp.AGAIN.endswith("which works only while its incubation has not started")
    assert str(caught.value).endswith(
        "\nno verdict written: the incubation goes on, and its verdict does not change by asking "
        "later"
    )


def test_the_lines_of_its_incubation_have_to_be_in_the_snapshot_of_github(frozen: Frozen) -> None:
    # Inc-11b = a: el ancla cubre la línea de la banda y la del `start`.
    chain = trials.location() / CHAIN
    raw = [b'{"event": "band_header"}', b'{"event": "band"}', b'{"event": "start"}']
    band, start = (
        timestamp.Line(CHAIN, f"the {what} of {frozen.id}", timestamp.sha256(line))
        for what, line in zip(("band", "start"), raw[1:], strict=True)
    )
    recipe = (
        "take a snapshot (scripts/snapshot-registry.sh), push it (`git push origin registro`) "
        "and run it again\n"
    )

    def refusal(lines: list[timestamp.Line], since: timestamp.Heads | None = None) -> str:
        with pytest.raises(timestamp.NotPushed) as caught:
            frozen.pushed(lines=lines, since=since)
        return str(caught.value)

    # Al arrancar: la foto de GitHub, de antes de su banda, o con solo su cabecera.
    at = frozen.github.push().registro[:12]
    chain.write_bytes(raw[0] + b"\n")
    assert refusal([band]).startswith(f"the band of {frozen.id} is not in {chain}: it was edited")
    chain.write_bytes(b"\n".join(raw[:2]) + b"\n")
    assert refusal([band]) == (
        f"the band of {frozen.id} (line 2) is not in the registry snapshot on GitHub (registro "
        f"at {at}, without {CHAIN}): {recipe}nothing started"
    )
    chain.write_bytes(raw[0] + b"\n")
    at = frozen.github.push().registro[:12]
    chain.write_bytes(b"\n".join(raw[:2]) + b"\n")
    assert f"(registro at {at}, 1 line): take a snapshot" in refusal([band])
    heads = frozen.github.push()
    assert frozen.pushed(lines=[band]) == heads

    # En el veredicto que cierra: además, la del `start`, la misma que la de la cadena local.
    chain.write_bytes(b"\n".join(raw) + b"\n")
    assert refusal([band, start], heads) == (
        f"the start of {frozen.id} (line 3) is not in the registry snapshot on GitHub (registro "
        f"at {heads.registro[:12]}, 2 lines): {recipe}no verdict written: the incubation goes on, "
        "and its verdict does not change by asking later"
    )
    later = frozen.github.push()
    assert frozen.pushed(lines=[band, start], since=heads) == later
    # Otro `start` en su lugar (la semilla de Inc-11, tirada otra vez tras subir la foto).
    again = b'{"event": "start", "at": "later"}'
    chain.write_bytes(b"\n".join([*raw[:2], again]) + b"\n")
    rolled = timestamp.Line(CHAIN, f"the start of {frozen.id}", timestamp.sha256(again))
    assert refusal([band, rolled], heads).startswith(
        f"{CHAIN} does not start with its snapshot on GitHub (registro at {later.registro[:12]}): "
        "it was edited, truncated or restored from an older copy"
    )


def test_the_request_sends_only_the_digest_and_keeps_the_valid_replies(tmp_path: Path) -> None:
    content = (FIXTURES / "frozen.json").read_bytes()
    sent: list[bytes] = []

    def capture(url: str, query: bytes) -> bytes:
        sent.append(query)
        return serve(url, query)

    replies, failures = timestamp.request(content, ["digicert", "sectigo"], capture)
    assert failures == [] and list(replies) == ["digicert", "sectigo"]
    assert replies["sectigo"] == (FIXTURES / "sectigo.tsr").read_bytes()
    # La petición lleva la huella y nada más del archivo.
    query = tmp_path / "query.tsq"
    query.write_bytes(sent[0])
    text = subprocess.run(["openssl", "ts", "-query", "-in", str(query), "-text"],
                          capture_output=True, text=True, check=True).stdout  # fmt: skip
    rows = [line.split(" - ")[1].split("   ")[0] for line in text.splitlines() if " - " in line]
    assert "".join(rows).replace(" ", "").replace("-", "") == timestamp.sha256(content)
    assert "Nonce: unspecified" in text and "Certificate required: yes" in text
    assert content not in sent[0] and len(sent[0]) < 100


def test_a_tsa_that_fails_or_answers_another_digest_gives_no_stamp() -> None:
    def down(url: str, query: bytes) -> bytes:
        raise OSError("connection refused")

    replies, failures = timestamp.request(b"other content", ["digicert", "sectigo"], serve)
    assert replies == {} and [f.split(":")[0] for f in failures] == ["digicert", "sectigo"]
    assert "message imprint mismatch" in failures[0]
    replies, failures = timestamp.request(b"x", ["digicert"], down)
    assert (replies, failures) == ({}, ["digicert: connection refused"])
    replies, failures = timestamp.request(b"x", ["sectigo"], lambda url, query: b"garbage")
    assert replies == {} and failures[0].startswith("sectigo: ")
    replies, failures = timestamp.request(b"x", ["sectigo"], lambda url, q: b"0" * 70_000)
    assert failures == [f"sectigo: a reply of more than {timestamp.MAX_REPLY} bytes"]

    def bad_status(url: str, query: bytes) -> bytes:
        raise http.client.BadStatusLine("x")  # no deriva de OSError

    replies, failures = timestamp.request(b"x", ["digicert", "sectigo"], bad_status)
    bad = "bad HTTP reply (BadStatusLine)"
    assert (replies, failures) == ({}, [f"digicert: {bad}", f"sectigo: {bad}"])
    # En los tests, la petición de verdad está cortada (conftest).
    replies, failures = timestamp.request(b"x", ["digicert"])
    assert replies == {} and "no network in the tests" in failures[0]


def test_a_stamp_signed_by_another_tsa_is_refused(tmp_path: Path) -> None:
    # Un sello bien formado y sobre la huella pedida, pero de un firmante que no es ninguna de
    # las TSA fijadas: con las raíces de verdad, no verifica.
    replies, failures = timestamp.request(b"x", timestamp.TSAS, LocalTsa(tmp_path / "tsa").post)
    assert replies == {} and len(failures) == 2
    assert all("unable to get local issuer certificate" in f for f in failures)


class Dribble(io.BufferedIOBase):
    """Una respuesta HTTP que da un byte por lectura, y cada lectura tarda un segundo."""

    def __init__(self, clock: list[float], size: int) -> None:
        self.clock, self.left = clock, size

    def read1(self, n: int = -1, /) -> bytes:
        self.clock[0] += 1
        self.left -= 1
        return b"0" if self.left >= 0 else b""


def test_the_reply_is_read_within_a_total_time(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]
    monkeypatch.setattr(timestamp.time, "monotonic", lambda: clock[0])
    reply = timestamp.read_reply(Dribble(clock, 5), 10)
    assert reply == b"00000"
    with pytest.raises(TimeoutError, match=f"within {timestamp.TIMEOUT} s"):
        timestamp.read_reply(Dribble(clock, 64), clock[0] + 10)
    # Lo que pasa de MAX_REPLY ya no se lee: `request` lo rechaza por grande.
    monkeypatch.setattr(timestamp, "MAX_REPLY", 3)
    assert timestamp.read_reply(Dribble(clock, 9), clock[0] + 99) == b"0000"


def test_a_tsa_slow_in_its_headers_is_cut_at_the_total_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Un servidor local, sin red, que manda la línea de estado y luego una cabecera byte a byte:
    # cada byte llega antes del plazo por operación de urlopen, así que solo lo corta el total.
    monkeypatch.setattr(timestamp, "TIMEOUT", 1)
    for proxy in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.delenv(proxy, raising=False)
    server = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def dribble() -> None:
        connection, _ = server.accept()
        with connection:
            ends = time.monotonic() + 10  # sin el plazo total, el test acabaría aquí, y en rojo
            with contextlib.suppress(OSError):
                connection.sendall(b"HTTP/1.0 200 OK\r\n")
                while not stop.is_set() and time.monotonic() < ends:
                    connection.sendall(b"X")
                    stop.wait(0.2)

    slow = threading.Thread(target=dribble)
    slow.start()
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="no complete reply within 1 s"):
            POST_QUERY(f"http://127.0.0.1:{server.getsockname()[1]}", b"query")
        assert time.monotonic() - started < 3
    finally:
        stop.set()
        slow.join()
        server.close()


def test_a_stamp_that_cannot_be_read_does_not_verify(tmp_path: Path) -> None:
    frozen = frozen_copy(tmp_path, ["sectigo"])
    timestamp.stamp_path(frozen, "digicert").mkdir()
    valid, problems = timestamp.stamps(frozen)
    assert [s.tsa for s in valid] == ["sectigo"]
    assert problems[0].startswith("sample.digicert.tsr does not verify (")


def test_the_time_of_a_stamp_and_of_a_refusal() -> None:
    text = "Status: Granted.\nTime stamp: Nov  3 09:05:07.250 2026 GMT\nAccuracy: unspecified\n"
    assert timestamp.stamp_time(text) == pd.Timestamp("2026-11-03 09:05:07.25", tz="UTC")
    with pytest.raises(ValueError, match="no timestamp in the reply .Rejection."):
        timestamp.stamp_time("Status info:\nStatus: Rejection.\n")


def test_the_incubation_starts_at_the_bar_after_the_latest_stamp() -> None:
    def at(time: str) -> timestamp.Stamp:
        return timestamp.Stamp("digicert", pd.Timestamp(time, tz="UTC"))

    # Por su cierre, como el catálogo: la de 21:30 a 21:45. La que cierra a las 21:30 empezó antes.
    assert timestamp.first_bar([at("2026-11-13 21:24:32")], "15m") == pd.Timestamp(
        "2026-11-13 21:45", tz="UTC"
    )
    # Justo en una apertura, la siguiente: ante la duda, más tarde.
    assert timestamp.first_bar([at("2026-11-13 21:30")], "15m") == pd.Timestamp(
        "2026-11-13 22:00", tz="UTC"
    )
    later = [at("2026-11-13 21:24:32"), at("2026-11-14 01:10")]
    assert timestamp.first_bar(later, "4h") == pd.Timestamp("2026-11-14 08:00", tz="UTC")
    with pytest.raises(ValueError, match="no valid stamp"):
        timestamp.first_bar([], "4h")


def test_without_openssl_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(SystemExit, match="openssl not found: .*nix develop"):
        timestamp.request(b"x", ["digicert"], serve)


def test_libressl_or_an_old_openssl_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    for version in (b"LibreSSL 4.3.2\n", b"OpenSSL 1.1.1w  11 Sep 2023\n", b""):
        monkeypatch.setattr(timestamp, "run", lambda *args, v=version: v)
        with pytest.raises(SystemExit, match="need OpenSSL 3 or later .*brew install openssl@3"):
            timestamp.openssl()
    monkeypatch.setattr(timestamp, "run", lambda *args: b"OpenSSL 3.5.9 29 Sep 2026\n")
    assert timestamp.openssl() == shutil.which("openssl")


def test_an_openssl_that_fails_or_writes_nothing_a_clear_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Revisor de la ronda del sello, m-3: un `openssl version` que falla salía con una traza, y
    # una petición vacía (openssl que sale con 0 sin escribir nada) se mandaba a las TSA.
    def broken(*args: str) -> bytes:
        raise subprocess.CalledProcessError(1, args, stderr=b"")

    monkeypatch.setattr(timestamp, "run", broken)
    with pytest.raises(SystemExit, match=r"version failed \(openssl exited with 1\): .*OpenSSL 3"):
        timestamp.openssl()
    asked: list[str] = []
    version = b"OpenSSL 3.5.9 29 Sep 2026\n"
    monkeypatch.setattr(timestamp, "run", lambda *args: version if "version" in args else b"")
    with pytest.raises(SystemExit) as refused:
        timestamp.request(b"x", timestamp.TSAS, lambda url, q: asked.append(url) or b"")
    assert refused.value.code == (
        "openssl could not write the timestamp request (it wrote nothing), so no TSA was asked "
        "and nothing was stamped: check the openssl in the PATH (it comes with `nix develop`)"
    )
    assert asked == []
