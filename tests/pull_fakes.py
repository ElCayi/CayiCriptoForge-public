"""Un `--pull` de punta a punta sin red: el script y la ingesta de verdad, con un ssh simulado.

El ssh falso ejecuta aquí el comando remoto, tal como llega, sobre una carpeta que hace de
servidor; el uv falso lanza la ingesta de verdad con la API simulada (tests/pull_child.py). Todo
vive en el directorio temporal del test: nada toca data/ ni la red.
"""

import gzip
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pandas as pd

from alarms_host import checkout
from cayiforge.data.bars import INTERVALS

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "record-hyperliquid.sh"
CHILD = ROOT / "tests" / "pull_child.py"
STATE = "/var/lib/hl-recorder"  # la carpeta de verdad en el servidor, que el ssh falso cambia
MIN = 60_000
END_FORMAT = "%Y%m%dT%H%M%SZ"


def step_of(interval: str) -> int:
    """La duración de `interval` en ms."""
    return int(INTERVALS[interval].delta / pd.Timedelta("1ms"))


def candles(interval: str, first: int, last: int, price: int = 100) -> list[dict]:
    """Velas como las da `candleSnapshot`, abiertas de `first` a `last` (ms, los dos incluidos).

    Cada minuto es igual, así que las de cualquier intervalo cuadran con las de los demás.
    """
    step = step_of(interval)
    minutes = step // MIN
    return [
        {"t": t, "T": t + step - 1, "s": "BTC", "i": interval,
         "o": str(price), "c": str(price + 1), "h": str(price + 2), "l": str(price - 1),
         "v": f"{1.5 * minutes}", "n": 7 * minutes}
        for t in range(-(-first // step) * step, last + 1, step)
    ]  # fmt: skip


def gz(content: object) -> bytes:
    """Un JSON comprimido como lo guarda el grabador: sin hora, siempre los mismos bytes."""
    return gzip.compress(json.dumps(content).encode(), mtime=0)


def stamp(ms: int) -> str:
    """El `<fin>` del nombre de un archivo grabado."""
    return f"{pd.Timestamp(ms, unit='ms', tz='UTC'):{END_FORMAT}}"


class Pc:
    """El checkout principal del PC, con sus datos, y el servidor que ve su ssh."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.repo, self.state = tmp_path / "main", tmp_path / "state"
        self.archive = self.repo / "data" / "raw" / "hyperliquid"
        self.calls = tmp_path / "ssh-calls"  # lo que recibió cada ssh, una línea JSON por llamada
        self.api = tmp_path / "api.json"
        self.api.write_text("{}")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "HL_"))}
        self.env.pop("DIRENV_REQUIRED", None)
        self.env |= {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        data = self.repo / "src" / "cayiforge" / "data"
        data.mkdir(parents=True)
        (data / "ingest.py").write_text("")
        (self.repo / ".gitignore").write_text("/data\n")
        ident = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
        for args in (["init", "-q", "-b", "main"], ["add", "."], [*ident, "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, env=self.env)
        self.state.mkdir()
        # A north se entra con el ssh/ del repo del script, que aún puede no tener su huella: aquí,
        # una copia con una inventada.
        self.north_script = checkout(tmp_path / "scripts-of-main", SCRIPT.name, "north")
        sender = self.north_script.with_name("hl-send.sh")
        sender.write_text((ROOT / "scripts" / sender.name).read_text())
        self.ssh()

    def ssh(self, status: int | None = None, cut: int | None = None) -> None:
        """Pone el ssh y el uv falsos.

        :param status: si se da, el ssh no llega al servidor y sale con ese código.
        :param cut: si se da, la conexión se corta tras esos bytes sin que ssh lo diga.
        """
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        fake = (
            "import json, subprocess, sys\n"
            "sent = sys.stdin.read()\n"
            f"with open({str(self.calls)!r}, 'a') as f:\n"
            "    print(json.dumps({'args': sys.argv[1:], 'stdin': sent}), file=f)\n"
            f"if {status!r} is not None:\n"
            f"    sys.exit({status!r})\n"
            f"remote = sys.argv[-1].replace({STATE!r}, {str(self.state)!r})\n"
            "done = subprocess.run(['sh', '-c', remote], input=sent.encode(),\n"
            "                      capture_output=True)\n"
            f"sys.stdout.buffer.write(done.stdout[:{cut!r}])\n"
            "sys.stderr.buffer.write(done.stderr)\n"
            "sys.exit(done.returncode)\n"
        )
        (self.tmp / "ssh.py").write_text(fake)
        python = shlex.quote(sys.executable)
        scripts = {
            "ssh": f'exec {python} -I {self.tmp / "ssh.py"} "$@"',
            # `uv run --frozen python -P -m cayiforge.data.ingest …`: los seis primeros sobran.
            "uv": f'shift 6; exec {python} -P {CHILD} {self.api} "$@"',
        }
        for name, body in scripts.items():
            (bin_dir / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
            (bin_dir / name).chmod(0o755)
        self.env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"

    def official(self, first: dict[str, int], last: int) -> None:
        """Pone lo que da la API: de cada intervalo, desde `first` (vacío si falta) hasta `last`."""
        rows = {i: candles(i, first[i], last) if i in first else [] for i in INTERVALS}
        self.api.write_text(json.dumps(rows))

    def on_server(self, name: str, data: bytes) -> Path:
        """Graba `data` en el servidor como `name`."""
        path = self.state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def run(self, *args: str, answers: str = "") -> subprocess.CompletedProcess[str]:
        """Lanza `record-hyperliquid.sh` sobre el checkout, con `answers` por la entrada."""
        script = self.north_script if "north" in args else SCRIPT
        return subprocess.run(
            ["bash", str(script), *args, str(self.repo)],
            env=self.env, input=answers, capture_output=True, text=True, check=False,
        )  # fmt: skip

    def ssh_calls(self) -> list[dict]:
        """Lo que recibió cada ssh: `args` y `stdin`."""
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def files(self) -> dict[str, bytes]:
        """Los archivos que hay en data/raw/hyperliquid, por su ruta."""
        found = (p for p in self.archive.rglob("*") if p.is_file())
        return {str(p.relative_to(self.archive)): p.read_bytes() for p in found}
