"""scripts/snapshot-hl-data.sh, sobre un repo de prueba con un worktree: nunca sobre el real."""

import fcntl
import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "snapshot-hl-data.sh"
TOOLS = ["git", "flock", "cmp", "sha256sum", "gitleaks"]
RAW = "data/raw/hyperliquid"
BARS = "data/catalog/data/bar/BTC-USD-PERP.HYPERLIQUID-1-MINUTE-LAST-EXTERNAL"
INCIDENT = f"20261116T004037Z-{'a' * 64}.tar"
ACCEPTED = f"20261117T154931Z-{'b' * 64}.tar"

pytestmark = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in TOOLS),
    reason=f"the Hyperliquid data snapshot needs {', '.join(TOOLS)}",
)


def span(first: str, last: str) -> str:
    """El nombre de un parquet del catálogo que va del día `first` al día `last`."""
    return f"2026-11-{first}T00-00-00-000000000Z_2026-11-{last}T00-00-00-000000000Z.parquet"


class Repo:
    """Un repo con el script, data/ ignorado con datos de Hyperliquid y Binance, y un worktree."""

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
        shutil.copy2(ROOT / ".gitleaks.toml", self.main)
        (self.main / ".gitignore").write_text("/data\n")
        self.git("-C", str(self.main), "add", ".")
        self.git("-C", str(self.main), "commit", "-qm", "x")
        self.git("-C", str(self.main), "worktree", "add", "-q", str(self.lane))

        raw = self.main / RAW
        self.write("data/catalog/.lock", "")
        self.write(f"{BARS}/{span('01', '02')}", "bars")
        self.write(
            "data/catalog/data/bar/BTCUSDT-PERP.BINANCE-1-MINUTE-LAST-EXTERNAL/x.parquet", ""
        )
        self.write(
            f"data/catalog/data/crypto_perpetual/BTC-USD-PERP.HYPERLIQUID/{span('02', '02')}", "i"
        )
        self.write(f"{RAW}/candles/1m/a.json.gz", "candles")
        self.write(f"{RAW}/marks/h.jsonl.gz", "mark")  # lo guarda el servidor
        self.write(f"{RAW}/revoked/marks/h0.jsonl.gz", "mark")
        self.write(f"{RAW}/BLOCKED", "blocked")
        self.write(f"{RAW}/.fills.jsonl.tmp", "half")  # a medio escribir
        self.write(f"{RAW}/pulls/{INCIDENT}", "evidence")
        self.write(f"{RAW}/pulls/{ACCEPTED}", "pruned some day")
        self.write(
            f"{RAW}/pulls.jsonl",
            f'{{"at":"x","tar":"{INCIDENT}","event":"incident"}}\n'
            f'{{"at":"y","tar":"{ACCEPTED}","event":"accepted"}}\n',
        )
        self.write(f"{RAW}/incidents.log", "BLOCKED\n")
        # Como la ingesta: lo reconstruido, en solo lectura, carpeta incluida.
        self.write(f"{RAW}/reconstructed/cryptohftdata/r.parquet", "trades")
        (raw / "reconstructed" / "cryptohftdata" / "r.parquet").chmod(0o444)
        (raw / "reconstructed" / "cryptohftdata").chmod(0o555)

    def write(self, name: str, text: str) -> None:
        """Escribe un archivo de datos en el principal, creando sus carpetas."""
        path = self.main / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def git(self, *args: str) -> str:
        """Ejecuta git con la identidad y la config del repo de prueba."""
        done = subprocess.run(["git", *args], env=self.env, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def snapshot(self, where: Path, *args: str) -> subprocess.CompletedProcess[str]:
        """Lanza el script del checkout `where`."""
        script = where / "scripts" / "snapshot-hl-data.sh"
        return subprocess.run([script, *args], env=self.env, capture_output=True, text=True)

    def files(self) -> dict[str, str]:
        """Lo que guarda la rama `datos-hl`: cada ruta y su contenido."""
        names = self.git("-C", str(self.main), "ls-tree", "-r", "--name-only", "datos-hl")
        return {n: self.git("-C", str(self.main), "show", f"datos-hl:{n}") for n in names.split()}

    def head(self) -> str:
        """El commit de la rama `datos-hl`."""
        return self.git("-C", str(self.main), "rev-parse", "datos-hl")


def test_what_north_records_stays_out_and_it_says_so(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    said = "north is NOT in the snapshot"
    done = repo.snapshot(repo.main)
    assert done.returncode == 0 and said not in done.stdout, done.stderr
    before = repo.files()
    for name in ("candles/1m/b.json.gz", "marks/h.jsonl.gz", "revoked/meta/m.json.gz", "BLOCKED",
                 "pulls.jsonl", f"pulls/{INCIDENT}"):  # fmt: skip
        repo.write(f"{RAW}/north/{name}", '{"tar":"gone.tar","event":"incident"}\n')
    done = repo.snapshot(repo.main)
    assert done.returncode == 0 and said in done.stdout, done.stderr
    assert repo.files() == before
    # Tampoco si hay otra cosa nueva que guardar.
    repo.write(f"{RAW}/candles/1m/c.json.gz", "more candles")
    done = repo.snapshot(repo.main)
    assert done.returncode == 0 and said in done.stdout, done.stderr
    assert repo.files().keys() - before.keys() == {f"{RAW}/candles/1m/c.json.gz"}


def test_it_saves_what_cannot_be_fetched_again_from_any_checkout(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    head = repo.git("-C", str(repo.main), "rev-parse", "HEAD")

    done = repo.snapshot(repo.lane)  # desde un worktree: lee los del principal
    assert done.returncode == 0, done.stderr
    saved = repo.files()
    manifest = saved.pop("MANIFEST.sha256")
    assert saved == {
        f"{BARS}/{span('01', '02')}": "bars",
        f"data/catalog/data/crypto_perpetual/BTC-USD-PERP.HYPERLIQUID/{span('02', '02')}": "i",
        f"{RAW}/candles/1m/a.json.gz": "candles",
        f"{RAW}/pulls/{INCIDENT}": "evidence",
        f"{RAW}/pulls.jsonl": (repo.main / RAW / "pulls.jsonl").read_text().strip(),
        f"{RAW}/incidents.log": "BLOCKED",
        f"{RAW}/reconstructed/cryptohftdata/r.parquet": "trades",
    }
    sums = {
        name: digest for digest, name in (line.split("  ", 1) for line in manifest.splitlines())
    }
    assert sums == {
        name: hashlib.sha256((repo.main / name).read_bytes()).hexdigest() for name in saved
    }
    # Ni el árbol, ni el índice, ni la rama de nadie.
    for checkout in (repo.main, repo.lane):
        assert repo.git("-C", str(checkout), "status", "--porcelain") == ""
    assert repo.git("-C", str(repo.main), "rev-parse", "HEAD") == head
    assert not (repo.lane / "data").exists()
    assert "nothing new" in repo.snapshot(repo.main).stdout

    first = repo.head()
    repo.write(f"{RAW}/candles/1m/b.json.gz", "more")
    (repo.main / RAW / "pulls" / ACCEPTED).unlink()  # la ingesta poda los aceptados
    (repo.main / RAW / "BLOCKED").unlink()
    assert repo.snapshot(repo.main).returncode == 0
    assert repo.git("-C", str(repo.main), "rev-parse", "datos-hl^") == first


def test_it_refuses_what_shrinks_unless_told_why(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    assert repo.snapshot(repo.main).returncode == 0
    saved = repo.head()
    candle, log = repo.main / RAW / "candles" / "1m" / "a.json.gz", repo.main / RAW / "pulls.jsonl"
    bars = repo.main / BARS

    candle.write_text("other")
    done = repo.snapshot(repo.main)
    assert done.returncode == 1 and "a.json.gz: changed or gone" in done.stderr
    candle.write_text("candles")
    text = log.read_text()
    log.write_text(text.replace('"y"', '"z"'))
    done = repo.snapshot(repo.main)
    assert done.returncode == 1 and "does not start with the previous" in done.stderr
    log.write_text(text)
    (bars / span("01", "02")).rename(bars / span("01", "01"))
    done = repo.snapshot(repo.main)
    assert done.returncode == 1 and "covered" in done.stderr
    assert repo.head() == saved

    # Lo que solo crece, y un archivo apartado tal cual por --revoke-since, sí se guardan.
    (bars / span("01", "01")).rename(bars / span("01", "03"))
    with log.open("a") as f:
        f.write('{"event":"accepted"}\n')
    (repo.main / RAW / "revoked" / "candles" / "1m").mkdir(parents=True)
    candle.rename(repo.main / RAW / "revoked" / "candles" / "1m" / "a.json.gz")
    done = repo.snapshot(repo.main)
    assert done.returncode == 0, done.stderr

    # Lo demás, solo con una nota, que queda en el commit.
    (repo.main / RAW / "revoked" / "candles" / "1m" / "a.json.gz").unlink()
    assert repo.snapshot(repo.main).returncode == 1
    done = repo.snapshot(repo.main, "--allow-shrink", "a test removed it")
    assert done.returncode == 0, done.stderr
    message = repo.git("-C", str(repo.main), "log", "-1", "--format=%B", "datos-hl")
    assert "a test removed it" in message and "a.json.gz: changed or gone" in message


def test_it_refuses_a_secret_a_huge_branch_and_a_running_ingest(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    # Generada aquí: escrita tal cual, el gitleaks de check.sh la vería en este archivo.
    key = "0x" + hashlib.sha256(b"a key").hexdigest()
    repo.write(f"{RAW}/fills.jsonl", f'{{"note": "{key}"}}\n')
    done = repo.snapshot(repo.main)
    assert done.returncode == 1 and "secret" in done.stderr and key not in done.stderr
    (repo.main / RAW / "fills.jsonl").unlink()

    huge = repo.main / RAW / "candles" / "1m" / "huge.json.gz"
    with huge.open("wb") as f:
        f.truncate(101 * 1024 * 1024)
    done = repo.snapshot(repo.main)
    assert done.returncode == 1 and "100 MiB cap" in done.stderr
    huge.unlink()

    with (repo.main / "data" / "catalog" / ".lock").open() as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)  # una ingesta en marcha
        done = repo.snapshot(repo.main)
    assert done.returncode == 1 and "locked" in done.stderr
    assert repo.git("-C", str(repo.main), "branch", "--list", "datos-hl") == ""


def test_a_new_clone_compares_with_origin_and_lost_data_are_not_saved(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    assert repo.snapshot(repo.main).returncode == 0
    clone = tmp_path / "clone"
    repo.git("clone", "-q", str(repo.main), str(clone))
    done = repo.snapshot(clone)
    assert done.returncode == 1 and "git branch datos-hl origin/datos-hl" in done.stderr
    repo.git("-C", str(clone), "branch", "datos-hl", "origin/datos-hl")
    done = repo.snapshot(clone)  # el clon no tiene data/
    assert done.returncode == 1 and "the data were lost" in done.stderr
