"""scripts/panel.sh: el badge llega solo del entorno y solo al panel; de un archivo, a nadie.

Ni de `.env.local` ni de `.env.worktree`, del que panel.sh y smoke.sh leen solo el puerto. Y con
los mismos programas falsos, smoke.sh y check.sh, que no pasan a nadie el badge de quien los lanza.
"""

import os
import re
import shutil
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
ENV = "CAYIFORGE_HEALTHCHECKS_BADGE"
# La clave falsa de test_panel_health.py, que .gitleaks.toml deja pasar.
URL = "https://healthchecks.io/badge/0f1e2d3c-fake-4b5a-badge-key0secret9/e5f6a7b8-2.json"
IN_FILE = "https://healthchecks.io/badge/0f1e2d3c-fake-4b5a-badge-key0secret9/a1b2c3d4-2/file.json"
# Lo que guarda cada programa falso, en un archivo con su nombre y su PID: sus argumentos en la
# primera línea y, debajo, su entorno. A smoke.sh, que le pregunta a uv por el python del entorno,
# uv le contesta con el python falso, y a check.sh, nix le dice que su sandbox está puesto (o lo
# que diga FAKE_NIX_SANDBOX). Con FAIL_ON, falla el que reciba justo esos argumentos.
RECORD = """#!/usr/bin/env bash
{ printf '%s\\n' "$*"; env; } > "$RECORDS/$(basename "$0").$$"
if [[ $* == *sys.executable* ]]; then
  echo "$(dirname "$0")/python"
fi
if [[ $(basename "$0") == nix && $* == "config show sandbox" ]]; then
  echo "${FAKE_NIX_SANDBOX-true}"
fi
if [[ $* == *" pytest "*test_pull_south.py && $* != *--ignore=* && -n ${SLOW_SERVERS:-} ]]; then
  # Los de los servidores, hasta que arranque el resto; si van en fila, no arranca nunca.
  for _ in {1..20}; do
    if grep -qe --ignore= "$RECORDS"/uv.*; then touch "$RECORDS/../together"; break; fi
    sleep 0.1
  done
fi
if [[ -n ${FAIL_ON:-} && $* == "$FAIL_ON" ]]; then
  exit 1
fi
"""
FAKES = ("pnpm", "uv", "secretspec", "python", "node", "git", "gitleaks", "nix")
# Lo de verdad que usan los scripts y los programas falsos, para lanzarlos sin el PATH de quien
# lanza los tests (y así sin un nix de verdad).
TOOLS = (
    "bash",
    "env",
    "basename",
    "dirname",
    "xargs",
    "grep",
    "head",
    "sed",
    "mktemp",
    "cat",
    "rm",
)
# Lo que quien lanza los tests puede llevar puesto y cambiaría lo que hacen los scripts: en un
# worktree, su PANEL_PORT; en el devShell, los binarios que check.sh usaría en vez de uv.
INHERITED = ("PANEL_PORT", "FAIL_ON", "RUFF", "BASEDPYRIGHT", "BIOME_BINARY")
# Los textos que los tests buscan en lo que recibe cada programa falso. Una variable de quien los
# lanza que llevara alguno (el devShell exporta `out`, con lo que sea) los haría fallar en falso.
SOUGHT = (ENV, "badge-key0secret9", "a1b2c3d4", "HYPERLIQUID_", "ONLY_IN_THE_FILE", "planted-7c1e")
# Lo que ningún script hace: llamar a secretspec, nombrar `.env.local`, cargar un archivo `.env` con
# `source` (o `.`) o pedirle a uv que lo cargue (`--env-file`, `UV_ENV_FILE`). Sí vale
# `--no-env-file`, que lo impide.
FORBIDDEN = re.compile(
    r"secretspec|\.env\.local|(?<!no-)env-file|ENV_FILE|(?:^|[\s;&|(])(?:source|\.)\s+\S*\.env"
)
SYNC = "sync --frozen"
PANEL = "run --frozen --no-sync --no-env-file python -m cayiforge.panel"


@dataclass(frozen=True)
class Call:
    """Una vez que se lanzó un programa falso: sus argumentos (con espacios), su entorno y su PID.

    `record` es todo lo que apuntó, tal cual.
    """

    args: str
    env: dict[str, str]
    pid: int
    record: str

    def sees(self, text: str) -> bool:
        """Dice si `text` le llegó: en un argumento o en el entorno, sea en un nombre o un valor."""
        return text in self.record


@dataclass(frozen=True)
class Launch:
    """Lo que pasó al lanzar un script: las llamadas a cada programa falso y cómo acabó bash.

    `pid` es el del bash que lo ejecutó.
    """

    calls: dict[str, list[Call]]
    result: subprocess.CompletedProcess[str]
    pid: int

    @property
    def everyone(self) -> list[Call]:
        """Todas las llamadas, de cualquier programa."""
        return [call for calls in self.calls.values() for call in calls]

    @property
    def panel(self) -> Call:
        """La llamada que arranca el panel: el único `uv run`."""
        (call,) = (call for call in self.calls["uv"] if call.args.startswith("run "))
        return call

    @property
    def installers(self) -> list[Call]:
        """Las llamadas que corren código de dependencias: todo pnpm y `uv sync`."""
        return [call for call in self.everyone if call is not self.panel]

    @property
    def started(self) -> bool:
        """Dice si el panel llegó a lanzarse."""
        return any(call.args.startswith("run ") for call in self.calls["uv"])


def run_script(
    tmp_path: Path,
    script: str,
    environ: dict[str, str],
    files: dict[str, str] | None = None,
    trace: bool = False,
    args: tuple[str, ...] = (),
    without: tuple[str, ...] = (),
    meminfo: str = "",
) -> Launch:
    """Lanza una copia de `script` con `environ`, en un repo que solo tiene `files` (nombre: texto).

    Los programas de FAKES son falsos: apuntan sus argumentos y su entorno, y salen. Con
    `without`, esos falsos no están, y el PATH solo lleva los falsos y TOOLS: como en una máquina
    que no los tiene. Con `meminfo`, el script lee eso como memoria de la máquina.
    """
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    text = (SCRIPTS / script).read_text()
    if meminfo:
        assert text.count("=/proc/meminfo\n") == 1
        (tmp_path / "meminfo").write_text(meminfo)
        text = text.replace("=/proc/meminfo\n", f"={tmp_path}/meminfo\n")
    (repo / "scripts" / script).write_text(text)
    for name, text in (files or {}).items():
        (repo / name).write_text(text)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in FAKES:
        if name in without:
            continue
        fake = bin_dir / name
        fake.write_text(RECORD)
        fake.chmod(0o755)
    records = tmp_path / "records"
    records.mkdir()
    base = {
        k: v
        for k, v in os.environ.items()
        if k not in INHERITED and not any(text in k or text in v for text in SOUGHT)
    }
    command = ["bash", *(["-x"] if trace else []), str(repo / "scripts" / script), *args]
    path = base["PATH"]
    if without:
        tools = tmp_path / "tools"
        tools.mkdir()
        for tool in TOOLS:
            (tools / tool).symlink_to(shutil.which(tool) or tool)
        path = str(tools)
    with subprocess.Popen(
        command,
        env={**base, **environ, "PATH": f"{bin_dir}:{path}", "RECORDS": str(records)},
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        stdout, stderr = process.communicate()
    result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    calls: dict[str, list[Call]] = {name: [] for name in FAKES}
    # En el orden en que se lanzaron (el de los pid), no en el del directorio, que cambia según el
    # sistema de archivos.
    for record in sorted(records.iterdir(), key=lambda record: int(record.name.split(".")[1])):
        name, pid = record.name.split(".")
        text = record.read_text()
        first, *lines = text.splitlines()
        env = dict(line.split("=", 1) for line in lines if "=" in line)
        calls[name].append(Call(first, env, int(pid), text))
    return Launch(calls, result, process.pid)


def run_panel(
    tmp_path: Path,
    environ: dict[str, str],
    files: dict[str, str] | None = None,
    trace: bool = False,
    args: tuple[str, ...] = (),
) -> Launch:
    """Lanza una copia de panel.sh (`run_script`)."""
    return run_script(tmp_path, "panel.sh", environ, files, trace, args)


def planted(pwned: Path) -> str:
    """Devuelve lo que un archivo no debe hacer llegar a nadie: variables, el badge y una orden."""
    return f"HYPERLIQUID_PK=falsa\n{ENV}={IN_FILE}\nONLY_IN_THE_FILE=planted-7c1e\ntouch {pwned}\n"


def assert_nothing_planted_arrived(launch: Launch, pwned: Path) -> None:
    """Comprueba que nada de `planted` llegó a nadie, ni como shell ni como texto, ni a la traza."""
    assert not pwned.exists()
    for text in ("HYPERLIQUID_PK", "ONLY_IN_THE_FILE", "planted-7c1e", "a1b2c3d4"):
        assert not [call for call in launch.everyone if call.sees(text)]
    assert "a1b2c3d4" not in launch.result.stderr + launch.result.stdout


def worktree_file(port: int, pwned: Path) -> str:
    """Devuelve un `.env.worktree` como el de worktree-ports, con `port` y, además, `planted`.

    Tras el puerto bueno va otro que no es un número: ni se ejecuta ni se toma.
    """
    return (
        "# Generated by worktree-ports.\n"
        "WORKTREE_SLUG=juicio\n"
        f"WORKTREE_PORT_BASE={port}\n"
        f"PANEL_PORT={port}\n"
        f"PANEL_PORT=$(touch {pwned})\n" + planted(pwned)
    )


def free_port() -> int:
    """Devuelve un puerto en el que ahora no escucha nadie."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_what_the_launcher_carries_does_not_reach_the_fakes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("out", f"{ENV}={IN_FILE} HYPERLIQUID_PK=falsa planted-7c1e")
    monkeypatch.setenv("FAIL_ON", SYNC)
    monkeypatch.setenv("PANEL_PORT", "45599")
    launch = run_panel(tmp_path, {})
    assert launch.result.returncode == 0, launch.result.stderr
    assert "PANEL_PORT" not in launch.panel.env
    assert not [call for call in launch.everyone if any(call.sees(text) for text in SOUGHT)]


def test_only_the_panel_sees_the_badge(tmp_path: Path) -> None:
    launch = run_panel(tmp_path, {ENV: URL}, args=("--root", "/somewhere"))
    assert launch.result.returncode == 0, launch.result.stderr
    assert sorted(call.args for call in launch.calls["pnpm"]) == [
        "--dir web build",
        "--dir web install --frozen-lockfile",
    ]
    # Las dependencias de Python se instalan antes y sin la URL; el panel ya no sincroniza.
    assert sorted(call.args for call in launch.calls["uv"]) == [f"{PANEL} --root /somewhere", SYNC]
    assert len(launch.installers) == 3
    # Ni con su nombre ni con otro, ni en un argumento: se mira el valor.
    assert not [call for call in launch.installers if call.sees(ENV) or call.sees(URL)]
    assert launch.panel.env[ENV] == URL
    # Sin PANEL_PORT en el entorno ni `.env.worktree`, el puerto lo pone el panel (5173).
    assert "PANEL_PORT" not in launch.panel.env


@pytest.mark.parametrize("environ", [{}, {ENV: ""}], ids=["unset", "empty"])
def test_without_the_variable_the_panel_starts_without_badge(
    tmp_path: Path, environ: dict[str, str]
) -> None:
    launch = run_panel(tmp_path, environ)
    assert launch.result.returncode == 0, launch.result.stderr
    assert launch.panel.args == PANEL
    assert all(ENV not in call.env for call in launch.everyone)


@pytest.mark.parametrize(
    ("environ", "expected"), [({}, None), ({ENV: URL}, URL)], ids=["alone", "with-the-environment"]
)
def test_env_local_is_ignored(
    tmp_path: Path, environ: dict[str, str], expected: str | None
) -> None:
    pwned = tmp_path / "pwned"
    launch = run_panel(tmp_path, environ, {".env.local": planted(pwned)}, trace=True)
    assert launch.result.returncode == 0, launch.result.stderr
    assert launch.panel.env.get(ENV) == expected
    assert not [call for call in launch.installers if call.sees(ENV) or call.sees(URL)]
    assert_nothing_planted_arrived(launch, pwned)


@pytest.mark.parametrize(
    ("environ", "expected"),
    [({}, "45520"), ({"PANEL_PORT": "45599"}, "45599")],
    ids=["from-the-file", "the-environment-wins"],
)
def test_env_worktree_gives_only_the_port(
    tmp_path: Path, environ: dict[str, str], expected: str
) -> None:
    pwned = tmp_path / "pwned"
    files = {".env.worktree": worktree_file(45520, pwned)}
    launch = run_panel(tmp_path, environ, files, trace=True)
    assert launch.result.returncode == 0, launch.result.stderr
    assert launch.panel.env["PANEL_PORT"] == expected
    # El badge no entra por el archivo: ni el panel lo recibe.
    assert not [call for call in launch.everyone if call.sees(ENV)]
    assert_nothing_planted_arrived(launch, pwned)


UNREADABLE = {
    "double-quoted": 'PANEL_PORT="45520"',
    "single-quoted": "PANEL_PORT='45520'",
    "export": "export PANEL_PORT=45520",
    "crlf": "PANEL_PORT=45520\r",
    "trailing-space": "PANEL_PORT=45520 ",
    "spaces-around": "PANEL_PORT = 45520",
    "comment-in-the-line": "PANEL_PORT=45520 # the panel",
    "six-digits": "PANEL_PORT=455200",
    "leading-zero": "PANEL_PORT=05173",
    "not-a-number": "PANEL_PORT=$(echo 45520)",
}


@pytest.mark.parametrize("line", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_an_unreadable_port_in_env_worktree_stops_the_panel(tmp_path: Path, line: str) -> None:
    # Seguir sin puerto sería arrancar en el 5173, el del panel de Cayi, sin decir por qué.
    pwned = tmp_path / "pwned"
    files = {".env.worktree": f"WORKTREE_SLUG=juicio\n{line}\n{planted(pwned)}"}
    launch = run_panel(tmp_path, {}, files, trace=True)
    assert launch.result.returncode == 1
    assert "panel.sh: cannot read PANEL_PORT in .env.worktree" in launch.result.stderr
    assert launch.everyone == []
    assert_nothing_planted_arrived(launch, pwned)
    # Con el puerto en el entorno, el archivo ni se mira.
    again = tmp_path / "again"
    again.mkdir()
    launch = run_panel(again, {"PANEL_PORT": "45599"}, files)
    assert launch.result.returncode == 0, launch.result.stderr
    assert launch.panel.env["PANEL_PORT"] == "45599"


def test_env_worktree_without_a_port_leaves_the_default(tmp_path: Path) -> None:
    # Un comentario que lo nombra no es un puerto mal escrito. Sin puerto, el del panel (5173).
    pwned = tmp_path / "pwned"
    text = f"# PANEL_PORT is assigned by worktree-ports\nWORKTREE_SLUG=juicio\n{planted(pwned)}"
    launch = run_panel(tmp_path, {}, {".env.worktree": text}, trace=True)
    assert launch.result.returncode == 0, launch.result.stderr
    assert "PANEL_PORT" not in launch.panel.env
    assert_nothing_planted_arrived(launch, pwned)


@pytest.mark.parametrize("from_the_environment", [False, True], ids=["file", "environment"])
def test_smoke_sh_takes_only_the_port_from_env_worktree(
    tmp_path: Path, from_the_environment: bool
) -> None:
    # Puertos libres: smoke.sh no arranca su panel si ya escucha alguien.
    in_file, expected = free_port(), free_port()
    environ = {ENV: URL, "TMPDIR": str(tmp_path)}
    if from_the_environment:
        environ["PANEL_PORT"] = str(expected)
    else:
        expected = in_file
    pwned = tmp_path / "pwned"
    files = {".env.worktree": worktree_file(in_file, pwned)}
    launch = run_script(tmp_path, "smoke.sh", environ, files, args=("a-run", "another-run"))
    # El panel falso no escucha: smoke.sh se rinde ahí, con pnpm, uv y el panel ya lanzados.
    assert launch.result.returncode == 1
    assert f"not listening on port {expected}" in launch.result.stderr
    assert len(launch.calls["pnpm"]) == 2
    (panel,) = launch.calls["python"]
    assert panel.args.startswith("-m cayiforge.panel ")
    assert panel.env["PANEL_PORT"] == str(expected)
    # Ni el badge de quien lanza la prueba ni el del archivo.
    assert not [call for call in launch.everyone if call.sees(ENV) or call.sees(URL)]
    assert_nothing_planted_arrived(launch, pwned)


@pytest.mark.parametrize(
    ("port", "files"),
    [
        ("5173", None),
        ("05173", None),
        ("0", None),
        ("", None),
        ("", {".env.worktree": "PANEL_PORT=5173\n"}),
    ],
    ids=["5173", "leading-zero", "zero", "empty", "5173-in-env-worktree"],
)
def test_smoke_sh_refuses_the_port_of_cayis_panel(
    tmp_path: Path, port: str, files: dict[str, str] | None
) -> None:
    # En el 5173 corre el panel de Cayi: la prueba pasaría contra él, o lo confundiría con el suyo.
    # "05173" también es el 5173 para Python.
    environ = {"PANEL_PORT": port, "TMPDIR": str(tmp_path)}
    launch = run_script(tmp_path, "smoke.sh", environ, files, args=("a-run", "another-run"))
    assert launch.result.returncode == 1
    assert "set PANEL_PORT to a free port other than 5173" in launch.result.stderr
    assert launch.everyone == []


def test_check_sh_passes_the_badge_to_nobody(tmp_path: Path) -> None:
    launch = run_script(tmp_path, "check.sh", {ENV: URL})
    # Llega hasta el final: lo último que lanza es la compilación de la interfaz.
    assert launch.result.returncode == 0, launch.result.stderr
    assert len([call for call in launch.calls["uv"] if " pytest " in call.args]) == 2
    assert "--dir web build" in [call.args for call in launch.calls["pnpm"]]
    assert launch.calls["gitleaks"]
    crates = sorted((ROOT / "server").glob("*/Cargo.toml"))
    # Todo el Rust de server/, solo en el sandbox de Nix.
    assert [call.args for call in launch.calls["nix"]] == [
        "config show sandbox",
        *(f"build .#{crate.parent.name} --no-link" for crate in crates),
    ]
    assert not [call for call in launch.everyone if call.sees(ENV) or call.sees(URL)]


def pytest_halves(launch: Launch) -> tuple[str, str]:
    """Los dos pytest de check.sh: el de los servidores y el del resto."""
    [rest] = [c.args for c in launch.calls["uv"] if "--ignore=" in c.args]
    [servers] = [c.args for c in launch.calls["uv"] if " pytest " in c.args and c.args != rest]
    return servers, rest


def test_check_sh_runs_every_test_file_in_one_of_its_two_halves(tmp_path: Path) -> None:
    servers, rest = pytest_halves(run_script(tmp_path, "check.sh", {}))
    named = [word for word in servers.split() if word.startswith("tests/")]
    ignored = [word.removeprefix("--ignore=") for word in rest.split() if "--ignore=" in word]
    # Lo que el segundo se salta es justo lo que corre el primero, y nada más lo limita.
    assert named == ignored and len(named) == len(set(named))
    assert all((ROOT / name).is_file() for name in named)
    assert rest.split()[:4] == ["run", "--frozen", "pytest", "-q"]
    assert all(word.startswith("--ignore=") for word in rest.split()[4:])
    assert servers.split()[:6] == ["run", "--frozen", "pytest", "-q", "-p", "no:cacheprovider"]
    assert servers.split()[6:] == named


@pytest.mark.parametrize(
    ("meminfo", "together"),
    [
        ("MemTotal: 15712256 kB\nMemAvailable:    5767168 kB\n", True),
        ("MemTotal: 15712256 kB\nMemAvailable:    5767167 kB\n", False),
        ("MemTotal: 15712256 kB\n", False),
    ],
    ids=["enough", "short", "unknown"],
)
def test_check_sh_runs_both_halves_at_once_only_with_memory_to_spare(
    tmp_path: Path, meminfo: str, together: bool
) -> None:
    launch = run_script(tmp_path, "check.sh", {"SLOW_SERVERS": "1"}, meminfo=meminfo)
    assert launch.result.returncode == 0, launch.result.stderr
    pytest_halves(launch)  # los dos corren siempre
    assert (tmp_path / "together").exists() == together
    assert ("one half after the other" in launch.result.stdout) != together


@pytest.mark.parametrize("half", [0, 1], ids=["servers", "the-rest"])
def test_check_sh_stops_if_either_half_fails(tmp_path: Path, half: int) -> None:
    (tmp_path / "first").mkdir()
    (tmp_path / "then").mkdir()
    halves = pytest_halves(run_script(tmp_path / "first", "check.sh", {}))
    launch = run_script(tmp_path / "then", "check.sh", {"FAIL_ON": halves[half]})
    assert launch.result.returncode == 1
    assert f"exit {int(half == 0)}; the rest: exit {int(half == 1)}" in launch.result.stderr
    assert not launch.calls["pnpm"]  # no sigue


@pytest.mark.parametrize("sandbox", ["false", "relaxed", ""])
def test_check_sh_refuses_nix_without_its_sandbox(tmp_path: Path, sandbox: str) -> None:
    # Sin el sandbox, el build.rs de una crate correría con red y con el usuario de quien la lanza.
    launch = run_script(tmp_path, "check.sh", {"FAKE_NIX_SANDBOX": sandbox})
    assert launch.result.returncode == 1
    assert f"nix says sandbox = {sandbox or '?'}" in launch.result.stderr
    assert [call.args for call in launch.calls["nix"]] == ["config show sandbox"]
    assert not launch.calls["pnpm"]  # no sigue


def test_check_sh_without_nix_says_so_and_goes_on(tmp_path: Path) -> None:
    # El repo arranca sin Nix: sin él no compila el Rust, pero lo dice y sigue con lo demás.
    launch = run_script(tmp_path, "check.sh", {}, without=("nix",))
    assert launch.result.returncode == 0, launch.result.stderr
    assert "nix is missing, so the Rust of server/ is NOT built or tested" in launch.result.stderr
    assert "--dir web build" in [call.args for call in launch.calls["pnpm"]]


@pytest.mark.parametrize("provider", [False, True], ids=["no-provider", "provider"])
@pytest.mark.parametrize(
    ("environ", "files"),
    [({}, None), ({ENV: URL}, None), ({}, {".env.local": f"{ENV}={IN_FILE}\n"})],
    ids=["no-badge", "badge-in-the-environment", "env-local"],
)
def test_secretspec_is_never_called(
    tmp_path: Path, environ: dict[str, str], files: dict[str, str] | None, provider: bool
) -> None:
    if provider:
        # Una máquina con el proveedor elegido, en el entorno y en la configuración de secretspec.
        config = tmp_path / "home" / ".config"
        (config / "secretspec").mkdir(parents=True)
        (config / "secretspec" / "config.toml").write_text('[defaults]\nprovider = "keyring"\n')
        machine = {"HOME": str(config.parent), "XDG_CONFIG_HOME": str(config)}
        environ = {**environ, **machine, "SECRETSPEC_PROVIDER": "keyring"}
    launch = run_panel(tmp_path, environ, files)
    assert launch.result.returncode == 0, launch.result.stderr
    assert launch.calls["secretspec"] == []


def test_no_script_calls_secretspec_or_loads_an_env_file() -> None:
    # Lo que ningún lanzamiento con programas falsos puede ver: una llamada que dependa de algo de
    # la máquina que el test no ponga, o un archivo que el test no plante. Y vale para todos los
    # scripts, no solo para panel.sh.
    scripts = sorted([*SCRIPTS.glob("*.sh"), *(ROOT / "server").rglob("*.sh")])
    assert SCRIPTS / "panel.sh" in scripts
    found = [
        f"{script.relative_to(ROOT)}: {line.strip()}"
        for script in scripts
        for line in script.read_text().splitlines()
        if not line.lstrip().startswith("#") and FORBIDDEN.search(line)
    ]
    assert found == []


@pytest.mark.parametrize(
    ("line", "forbidden"),
    [
        ("secretspec run -- ./scripts/panel.sh", True),
        ("cat .env.local", True),
        ("source .env", True),
        ('  . "$PWD/.env.worktree"', True),
        ("set -a; source ./.env; set +a", True),
        ("UV_ENV_FILE=.env exec uv run --frozen python -m cayiforge.panel", True),
        ("exec uv run --env-file .env python -m cayiforge.panel", True),
        ("exec uv run --frozen --no-sync --no-env-file python -m cayiforge.panel", False),
        ("  port=$(sed -n 's/^PANEL_PORT=//p' .env.worktree | tail -n 1)", False),
        ("if [[ -z ${PANEL_PORT:-} && -f .env.worktree ]]; then", False),
        ('cd "$(dirname "$0")/.."', False),
    ],
)
def test_what_the_forbidden_pattern_catches(line: str, forbidden: bool) -> None:
    assert bool(FORBIDDEN.search(line)) is forbidden


@pytest.mark.parametrize("step", ["--dir web install --frozen-lockfile", "--dir web build", SYNC])
def test_a_failed_step_never_starts_the_panel(tmp_path: Path, step: str) -> None:
    # Si no, el panel arrancaría con dependencias o con una interfaz viejas, sin avisar.
    launch = run_panel(tmp_path, {ENV: URL, "FAIL_ON": step})
    assert launch.result.returncode != 0
    assert step in [call.args for call in launch.everyone]
    assert not launch.started


def test_the_panel_replaces_the_script(tmp_path: Path) -> None:
    # `exec`: el PID de panel.sh pasa a ser el del panel, y pararlo por ese PID para el panel.
    launch = run_panel(tmp_path, {})
    assert launch.result.returncode == 0, launch.result.stderr
    assert launch.panel.pid == launch.pid


@pytest.mark.parametrize(
    "value", ["$(touch {pwned})", "`touch {pwned}`", "x; touch {pwned}", "a  b*"]
)
def test_the_value_is_text_never_shell(tmp_path: Path, value: str) -> None:
    pwned = tmp_path / "pwned"
    text = value.format(pwned=pwned)
    launch = run_panel(tmp_path, {ENV: text})
    assert launch.result.returncode == 0, launch.result.stderr
    assert not pwned.exists()
    assert launch.panel.env[ENV] == text


def test_bash_x_never_prints_the_url(tmp_path: Path) -> None:
    launch = run_panel(tmp_path, {ENV: URL}, trace=True)
    assert launch.result.returncode == 0, launch.result.stderr
    # La traza sigue, sin la URL.
    assert "pnpm --dir web build" in launch.result.stderr
    assert "uv sync --frozen" in launch.result.stderr
    assert launch.panel.env[ENV] == URL
    output = launch.result.stderr + launch.result.stdout
    assert URL not in output
    assert "e5f6a7b8" not in output
    assert "badge-key0secret9" not in output
