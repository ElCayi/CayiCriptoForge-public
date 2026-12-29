"""scripts/snapshot-registry.sh, sobre un repo de prueba con un worktree: nunca sobre el real."""

import base64
import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from cayiforge.backtest import band, freeze, store, timestamp, trials
from cayiforge.backtest.chain import not_grown
from test_timestamp import snapshot

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "snapshot-registry.sh"
TOOLS = ["git", "flock", "cmp", "comm", "du", "cut"]

pytestmark = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in TOOLS),
    reason=f"the registry snapshot needs {', '.join(TOOLS)}",
)


class Repo:
    """Un repo con el script, trials/, workspaces/ y los dibujos ignorados, y un worktree suyo."""

    def __init__(self, tmp_path: Path) -> None:
        self.main, self.lane = tmp_path / "main", tmp_path / "lane"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env |= {
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
        }  # fmt: skip
        self.git("init", "-q", str(self.main))
        (self.main / "scripts").mkdir()
        shutil.copy2(SCRIPT, self.main / "scripts")
        ignored = "/trials\n/workspaces\n/drawings\n/drawings-journal\n/runs\n"
        (self.main / ".gitignore").write_text(ignored)
        self.git("-C", str(self.main), "add", ".")
        self.git("-C", str(self.main), "commit", "-qm", "x")
        self.git("-C", str(self.main), "worktree", "add", "-q", str(self.lane))
        (self.main / "trials" / "returns").mkdir(parents=True)
        (self.main / "workspaces").mkdir()
        self.log = self.main / "trials" / "trials.jsonl"

    def git(self, *args: str) -> str:
        """Ejecuta git con la identidad y la config del repo de prueba."""
        done = subprocess.run(["git", *args], env=self.env, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def snapshot(self, where: Path) -> subprocess.CompletedProcess[str]:
        """Lanza el script del checkout `where`."""
        script = where / "scripts" / "snapshot-registry.sh"
        return subprocess.run([script], env=self.env, capture_output=True, text=True)

    def files(self) -> dict[str, str]:
        """Lo que guarda la rama `registro`: cada ruta y su contenido."""
        names = self.git("-C", str(self.main), "ls-tree", "-r", "--name-only", "registro")
        return {n: self.git("-C", str(self.main), "show", f"registro:{n}") for n in names.split()}


def test_it_saves_only_growth_from_any_checkout(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    repo.log.write_text('{"event": "launch"}\n')
    (repo.main / "trials" / "returns" / "r1.parquet").write_text("one")
    (repo.main / "trials" / "returns" / ".r2.parquet.tmp").write_text("half")  # a medio escribir
    (repo.main / "workspaces" / "a.json").write_text("{}")
    head = repo.git("-C", str(repo.main), "rev-parse", "HEAD")

    done = repo.snapshot(repo.lane)  # desde un worktree: lee los del principal
    assert done.returncode == 0, done.stderr
    assert repo.files() == {
        "trials/trials.jsonl": '{"event": "launch"}',
        "trials/returns/r1.parquet": "one",
        "workspaces/a.json": "{}",
    }
    # Ni el árbol, ni el índice, ni la rama de nadie.
    for checkout in (repo.main, repo.lane):
        assert repo.git("-C", str(checkout), "status", "--porcelain") == ""
    assert repo.git("-C", str(repo.main), "rev-parse", "HEAD") == head
    assert not (repo.lane / "trials").exists()
    assert "nothing new" in repo.snapshot(repo.main).stdout

    first = repo.git("-C", str(repo.main), "rev-parse", "registro")
    with repo.log.open("a") as f:
        f.write('{"event": "result"}\n')
    (repo.main / "workspaces" / "a.json").unlink()  # los espacios sí cambian
    assert repo.snapshot(repo.main).returncode == 0
    assert repo.git("-C", str(repo.main), "rev-parse", "registro^") == first
    assert "workspaces/a.json" not in repo.files()


def test_it_refuses_an_edited_registry_or_a_lost_return(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    repo.log.write_text('{"i": 1}\n{"i": 2}\n')
    returns = repo.main / "trials" / "returns" / "r1.parquet"
    returns.write_text("one")
    assert repo.snapshot(repo.main).returncode == 0
    saved = repo.git("-C", str(repo.main), "rev-parse", "registro")

    repo.log.write_text('{"i": 1}\n{"i": 7}\n{"i": 3}\n')
    done = repo.snapshot(repo.main)
    assert done.returncode == 1 and "does not start with the previous" in done.stderr
    repo.log.write_text('{"i": 1}\n{"i": 2}\n{"i": 3}\n')
    returns.write_text("other")
    done = repo.snapshot(repo.main)
    assert done.returncode == 1 and "r1.parquet" in done.stderr
    returns.unlink()
    assert repo.snapshot(repo.main).returncode == 1
    repo.log.unlink()
    done = repo.snapshot(repo.main)
    assert done.returncode == 1 and "the registry was lost" in done.stderr
    assert repo.git("-C", str(repo.main), "rev-parse", "registro") == saved


def test_the_chain_of_the_incubations_is_saved_and_only_grows(tmp_path: Path) -> None:
    # Inc-2 (diseño, 8.1 = a): bandas, arranques y veredictos ya no viven solo en el PC.
    repo = Repo(tmp_path)
    repo.log.write_text('{"event": "freeze"}\n')
    chain = repo.main / "trials" / band.LOG
    saved = f"{timestamp.SNAPSHOT_DIR}/{band.LOG}"  # donde la busca `timestamp.pushed`
    assert repo.snapshot(repo.main).returncode == 0 and saved not in repo.files()
    chain.write_text('{"event": "band_header"}\n')
    # Ni los borradores de las bandas ni los candados: sus carpetas empiezan por punto.
    for folder in (band.DRAFTS, ".incubate"):
        (repo.main / "trials" / folder).mkdir()
        (repo.main / "trials" / folder / "x.jsonl").write_text("{}\n")
    assert repo.snapshot(repo.lane).returncode == 0
    assert repo.files() == {
        "trials/trials.jsonl": '{"event": "freeze"}',
        saved: '{"event": "band_header"}',
    }
    with chain.open("a") as f:
        f.write('{"event": "band"}\n')
    assert repo.snapshot(repo.main).returncode == 0
    assert repo.files()[saved] == '{"event": "band_header"}\n{"event": "band"}'
    kept = repo.git("-C", str(repo.main), "rev-parse", "registro")
    # Una línea editada, la cola quitada o la cadena perdida entera: nada guardado.
    for content in ('{"event": "band_header"}\n{"event": "other"}\n', '{"event": "band_h', None):
        if content is None:
            chain.unlink()
        else:
            chain.write_text(content)
        done = repo.snapshot(repo.main)
        assert done.returncode == 1, content
        assert f"{saved} does not start with the previous snapshot" in done.stderr
    assert repo.git("-C", str(repo.main), "rev-parse", "registro") == kept


def test_the_daily_paths_of_the_bands_are_saved_and_only_grow(tmp_path: Path) -> None:
    # §3 del run 41: el camino diario de cada banda, en la foto, como returns/ (principal,
    # 2026-12-12): solo archivos nuevos, ninguno cambia ni desaparece.
    repo = Repo(tmp_path)
    repo.log.write_text('{"event": "freeze"}\n')
    days = repo.main / "trials" / band.BAND_DAYS
    days.mkdir()
    (days / "a.json").write_text('{"frozen_id": "a"}\n')
    (days / ".b.json.tmp").write_text("{")  # a medio escribir: con punto, no va
    done = repo.snapshot(repo.main)
    assert done.returncode == 0, done.stderr
    saved = f"{timestamp.SNAPSHOT_DIR}/{band.BAND_DAYS}"
    assert repo.files() == {
        "trials/trials.jsonl": '{"event": "freeze"}',
        f"{saved}/a.json": '{"frozen_id": "a"}',
    }
    (days / "b.json").write_text('{"frozen_id": "b"}\n')
    assert repo.snapshot(repo.lane).returncode == 0
    assert set(repo.files()) == {"trials/trials.jsonl", f"{saved}/a.json", f"{saved}/b.json"}
    kept = repo.git("-C", str(repo.main), "rev-parse", "registro")
    # Uno cambiado, o uno que falta: nada guardado.
    (days / "a.json").write_text('{"frozen_id": "x"}\n')
    done = repo.snapshot(repo.main)
    assert done.returncode == 1 and f"{saved}/a.json" in done.stderr
    assert "files of trials/band-days changed or disappeared" in done.stderr
    (days / "a.json").unlink()
    assert repo.snapshot(repo.main).returncode == 1
    assert repo.git("-C", str(repo.main), "rev-parse", "registro") == kept


def test_it_warns_when_the_registry_weighs_more_than_200_mb(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    repo.log.write_text('{"event": "freeze"}\n')
    done = repo.snapshot(repo.main)
    assert done.returncode == 0 and "200 MB" not in done.stderr
    # Sin escribir 201 MB (el /tmp puede ser memoria): un `du` que dice que pesa eso, delante en
    # el PATH. Con otro archivo nuevo, para que la foto tenga algo que guardar.
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "du").write_text(f"#!/bin/sh\necho '{201 * 1024}\t$2'\n")
    (fake / "du").chmod(0o755)
    repo.env["PATH"] = f"{fake}:{repo.env['PATH']}"
    (repo.main / "trials" / "returns" / "r1.parquet").write_text("one")
    done = repo.snapshot(repo.main)
    assert done.returncode == 0, done.stderr
    assert "warning: trials/ weighs 201 MB in this snapshot, more than 200 MB" in done.stderr


def test_a_lost_chain_of_the_incubations_is_not_started_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Sin su banda, `band.compute` calcularía otra: elegir entre bandas (revisor del paso 3, M-4).
    repo = Repo(tmp_path)
    root, chain = repo.main / "trials", repo.main / "trials" / band.LOG
    repo.log.write_text('{"event": "freeze"}\n')
    assert repo.snapshot(repo.main).returncode == 0
    monkeypatch.setattr(store, "REPO", repo.main)
    assert trials.is_common(root)
    # Antes de la primera banda no hay nada que perder: la cadena empieza sola.
    first = band.append({"event": "band_header"}, root)
    assert first["prev"] is None and repo.snapshot(repo.main).returncode == 0
    for lost in ("missing", "emptied"):
        chain.unlink(missing_ok=True)
        if lost == "emptied":
            chain.touch()
        with pytest.raises(band.Refused) as caught:
            band.append({"event": "band_header"}, root)
        assert "the chain of the incubations was lost" in str(caught.value)
        assert str(caught.value).endswith(
            f"git show refs/heads/registro:trials/{band.LOG} > {chain}"
        )
        # Sin crearla ni escribir nada.
        assert chain.exists() == (lost == "emptied")
        assert not chain.exists() or chain.read_bytes() == b""
    # Lo que dice el mensaje la devuelve, y sigue desde ahí.
    chain.write_text(repo.git("-C", str(repo.main), "show", f"registro:trials/{band.LOG}") + "\n")
    assert band.append({"event": "band"}, root)["prev"] is not None
    # Si git no dice qué fotos hay, tampoco se empieza; fuera del registro común, sí.
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setattr(store, "REPO", plain)
    with pytest.raises(band.Refused, match="git cannot say whether a snapshot of the registry"):
        band.append({"event": "band_header"}, plain / "trials")
    assert not (plain / "trials").exists()
    assert band.append({"event": "band_header"}, tmp_path / "elsewhere")["prev"] is None


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="needs gitleaks (check.sh)")
def test_gitleaks_passes_a_snapshot_but_not_a_key_in_it(tmp_path: Path) -> None:
    # check.sh pasa gitleaks por --all, también por `registro`: un trial_key no es una clave.
    repo = Repo(tmp_path)
    # Generados aquí: escritos tal cual, el gitleaks de check.sh los vería en este archivo.
    key = hashlib.sha256(b"a trial").hexdigest()
    secret = base64.b64encode(hashlib.sha256(b"a secret").digest()).decode()[:32]
    repo.log.write_text(f'{{"event": "result", "status": "ok", "trial_key": "{key}"}}\n')
    assert repo.snapshot(repo.main).returncode == 0

    def leaks() -> int:
        cmd = ["gitleaks", "--config", str(ROOT / ".gitleaks.toml"), "--no-banner",
               "--log-level", "error", "git", "--log-opts=--all", str(repo.main)]  # fmt: skip
        return subprocess.run(cmd, env=repo.env, capture_output=True).returncode

    assert leaks() == 0
    # El allowlist es solo para esa forma: una clave de verdad en el registro sigue saltando.
    with repo.log.open("a") as f:
        f.write(f'{{"event": "x", "trial_key": "{secret}"}}\n')
    assert repo.snapshot(repo.main).returncode == 0
    assert leaks() == 1


def test_a_new_clone_compares_with_origin_registro(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    repo.log.write_text('{"i": 1}\n{"i": 2}\n')
    assert repo.snapshot(repo.main).returncode == 0
    # Un PC nuevo: el clon solo trae origin/registro, y un registro que perdió la cola.
    clone = tmp_path / "clone"
    repo.git("clone", "-q", str(repo.main), str(clone))
    (clone / "trials").mkdir()
    (clone / "trials" / "trials.jsonl").write_text('{"i": 1}\n')
    done = repo.snapshot(clone)
    assert done.returncode == 1 and "git branch registro origin/registro" in done.stderr
    repo.git("-C", str(clone), "branch", "registro", "origin/registro")
    done = repo.snapshot(clone)
    assert done.returncode == 1 and "does not start with the previous" in done.stderr


def test_a_registro_branch_from_elsewhere_is_refused_with_its_reason(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    repo.log.write_text('{"i": 1}\n')
    git = ["-C", str(repo.main)]
    empty = repo.git(*git, "hash-object", "-w", "-t", "tree", "/dev/null")
    commit = repo.git(*git, "commit-tree", empty, "-m", "x")
    repo.git(*git, "update-ref", "refs/heads/registro", commit)
    done = repo.snapshot(repo.main)
    assert done.returncode == 1 and "has no trials/trials.jsonl" in done.stderr


def test_the_script_and_freeze_agree_on_the_snapshot(tmp_path: Path) -> None:
    # La rama, la ruta y la comparación están en bash y en Python (freeze.not_grown): que no se
    # separen sin que se vea.
    repo = Repo(tmp_path)
    repo.log.write_text('{"n": 0}\n')
    assert repo.snapshot(repo.main).returncode == 0
    with repo.log.open("a") as f:
        f.write('{"n": 1}\n')
    assert freeze.not_grown(repo.main, repo.main / "trials") is None
    assert repo.snapshot(repo.main).returncode == 0
    repo.log.write_text('{"n": 9}\n{"n": 1}\n')  # la primera línea, editada
    assert repo.snapshot(repo.main).returncode == 1
    assert "does not start with its snapshot" in (
        freeze.not_grown(repo.main, repo.main / "trials") or ""
    )


def test_an_empty_chain_is_not_saved_nor_counted_as_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del 4b, m-2 (su sonda PB): una cadena de 0 bytes (un corte entre crearla y escribir
    # su primera línea) guardada en la foto bloqueaba `band.append` para siempre.
    repo = Repo(tmp_path)
    root, chain = repo.main / "trials", repo.main / "trials" / band.LOG
    repo.log.write_text('{"event": "freeze"}\n')
    chain.touch()
    done = repo.snapshot(repo.main)
    assert done.returncode == 0, done.stderr
    assert set(repo.files()) == {"trials/trials.jsonl"}  # sin la cadena vacía
    # Una foto de antes de esto, con la cadena vacía dentro: tampoco cuenta como "la tenía".
    snapshot(repo.main, root)
    assert repo.files()[f"trials/{band.LOG}"] == ""
    monkeypatch.setattr(store, "REPO", repo.main)
    assert trials.is_common(root)
    assert band.append({"event": "band_header"}, root)["prev"] is None
    # Y la foto siguiente la guarda, sin compararla con la vacía.
    done = repo.snapshot(repo.main)
    assert done.returncode == 0, done.stderr
    assert repo.files()[f"trials/{band.LOG}"] == chain.read_text().rstrip("\n")


def test_in_the_common_registry_append_refuses_a_chain_that_does_not_start_with_its_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del 4b, m-3: recortada (o restaurada de una copia vieja), lo que se añadiera sería
    # elegir. `chain.not_grown` es la comparación del script, en Python.
    repo = Repo(tmp_path)
    root, chain = repo.main / "trials", repo.main / "trials" / band.LOG
    repo.log.write_text('{"event": "freeze"}\n')
    monkeypatch.setattr(store, "REPO", repo.main)
    band.append({"event": "band_header"}, root)
    band.append({"event": "band"}, root)
    assert repo.snapshot(repo.main).returncode == 0
    assert not_grown(root, repo.main) is None
    kept = chain.read_bytes()
    chain.write_bytes(kept.splitlines(keepends=True)[0])
    said = not_grown(root, repo.main) or ""
    assert said.startswith(f"{chain} does not start with its snapshot refs/heads/registro")
    with pytest.raises(band.Refused, match="does not start with its snapshot"):
        band.append({"event": "band"}, root)
    assert repo.snapshot(repo.main).returncode == 1  # el script dice lo mismo
    # Fuera del común no se mira: los de los tests y el de ejemplo no tienen fotos.
    assert band.append({"event": "x"}, tmp_path / "elsewhere")["prev"] is None
    chain.write_bytes(kept)
    assert band.append({"event": "check"}, root)["prev"] is not None


def test_it_saves_the_drawings_and_their_journal(tmp_path: Path) -> None:
    """Los dibujos y su diario van en la foto como los espacios: tal cual, sin `.lock`."""
    repo = Repo(tmp_path)
    repo.log.write_text('{"event": "launch"}\n')
    drawings = repo.main / "drawings"
    drawings.mkdir()
    (drawings / "scratch.json").write_text('{"version": 1}')
    (drawings / ".lock").write_text("")
    journal = repo.main / "drawings-journal"
    journal.mkdir()
    (journal / "scratch.jsonl").write_text('{"op": "create"}\n')
    assert repo.snapshot(repo.main).returncode == 0
    files = repo.files()
    assert files["drawings/scratch.json"] == '{"version": 1}'
    assert files["drawings-journal/scratch.jsonl"] == '{"op": "create"}'
    assert "drawings/.lock" not in files
    # Un dibujo borrado sale de la foto siguiente; el diario sigue creciendo.
    (drawings / "scratch.json").unlink()
    with (journal / "scratch.jsonl").open("a") as f:
        f.write('{"op": "delete-space"}\n')
    assert repo.snapshot(repo.main).returncode == 0
    files = repo.files()
    assert "drawings/scratch.json" not in files
    assert files["drawings-journal/scratch.jsonl"].endswith('{"op": "delete-space"}')
