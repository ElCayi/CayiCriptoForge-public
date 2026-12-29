"""scripts/record-hyperliquid.sh: graba solo desde el principal en main y con su código limpio."""

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from cayiforge.data import recorded

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "record-hyperliquid.sh"
# git sin la configuración del usuario ni la del sistema: sus firmas y su identidad no entran.
GIT_ISOLATED = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def guarded() -> list[str]:
    """Devuelve las rutas que el script vigila, tal como las declara su `guarded=(...)`."""
    (body,) = re.findall(r"^guarded=\(([^)]*)\)", SCRIPT.read_text(), re.MULTILINE)
    return body.split()


def test_guards_every_module_the_ingest_imports() -> None:
    # Si la ingesta empieza a importar otra parte de cayiforge, un cambio sin commitear allí
    # cambiaría lo que graba sin que el script lo viera.
    code = (
        "import json, sys, cayiforge.data.ingest\n"
        "print(json.dumps([m.__file__ for n, m in sys.modules.items()"
        " if n.split('.')[0] == 'cayiforge']))"
    )
    out = subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True)
    files = [Path(f).resolve() for f in json.loads(out.stdout)]
    paths = [ROOT / g for g in guarded()]
    assert len(files) > 1
    for f in files:
        assert any(f == p or p in f.parents for p in paths), f"{f} is not in guarded=(...)"


def git(repo: Path, *args: str) -> None:
    """Ejecuta git en `repo` con una identidad de prueba y sin configuración ajena."""
    env = {**os.environ, **GIT_ISOLATED}
    ident = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
    cmd = ["git", "-C", str(repo), *ident, *args]
    subprocess.run(cmd, check=True, env=env, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Un checkout mínimo en main con el código de datos commiteado."""
    repo = tmp_path / "main"
    (repo / "src" / "cayiforge" / "data").mkdir(parents=True)
    (repo / "src" / "cayiforge" / "data" / "ingest.py").write_text("")
    (repo / "README.md").write_text("")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    return repo


def record(
    repo: Path,
    tmp_path: Path,
    *options: str,
    ssh_status: int = 0,
    uv_status: int = 0,
    **extra_env: str,
) -> subprocess.CompletedProcess[str]:
    """Lanza el script sobre `repo` con un uv y un ssh falsos que solo anotan cómo los llamaron.

    El uv anota también dónde, y el tamaño del tar si se lo pasan, y sale con `uv_status`; el ssh
    escribe "TAR" y sale con `ssh_status`. El entorno es el de los tests sin `DIRENV_REQUIRED`,
    más `extra_env`.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    uv = bin_dir / "uv"
    uv.write_text(
        '#!/usr/bin/env bash\necho "uv $* in $PWD"\n'
        'if [[ $* == *--recorded-tar* ]]; then wc -c < "${@: -1}"; fi\n'
        f"exit {uv_status}\n"
    )
    ssh = bin_dir / "ssh"
    ssh.write_text(f'#!/usr/bin/env bash\necho "ssh $*" >&2\nprintf TAR\nexit {ssh_status}\n')
    for fake in (uv, ssh):
        fake.chmod(0o755)
    env = {**os.environ, **GIT_ISOLATED, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    env.pop("DIRENV_REQUIRED", None)
    env.update(extra_env)
    return subprocess.run(
        ["bash", str(SCRIPT), *options, str(repo)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_records_from_a_clean_main(repo: Path, tmp_path: Path) -> None:
    (repo / "README.md").write_text("changed")  # fuera de lo vigilado: no impide grabar
    result = record(repo, tmp_path)
    assert result.returncode == 0, result.stderr
    ingest = "uv run --frozen python -P -m cayiforge.data.ingest --source hyperliquid"
    assert result.stdout.strip() == f"{ingest} in {repo}"


def test_pull_brings_the_server_recordings_in_one_connection(repo: Path, tmp_path: Path) -> None:
    result = record(repo, tmp_path, "--pull")
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("ssh ") == 1
    assert "ssh -F ssh/config south-cayi cd /var/lib/hl-recorder || exit 2;" in result.stderr
    ingest, size = result.stdout.strip().split("\n")
    assert ingest.startswith("uv run --frozen python -P -m cayiforge.data.ingest --source ")
    assert "--recorded-tar /" in ingest
    assert size == "3"  # el tar que dio ssh, entero
    assert not Path(ingest.split("--recorded-tar ")[1].split()[0]).exists()  # y luego se borra


def pull_from(
    repo: Path,
    tmp_path: Path,
    state: Path,
    mark_cap: int | None = None,
    on_server: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Lanza `--pull` con un ssh falso que ejecuta aquí el comando remoto, sobre `state`.

    El ssh falso guarda lo que le llega por la entrada en `tmp_path/stdin` y se lo pasa al
    comando remoto. Con `mark_cap`, cambia el tope de bytes del mark por pull por ese; con
    `on_server`, el comando remoto ve además esas órdenes falsas (nombre: cuerpo en bash).

    :returns: el resultado y los miembros del tar que llegó a la ingesta.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    server_bin = tmp_path / "server-bin"
    server_bin.mkdir(exist_ok=True)
    for name, body in (on_server or {}).items():
        (server_bin / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (server_bin / name).chmod(0o755)
    uv = bin_dir / "uv"
    uv.write_text(f'#!/usr/bin/env bash\ncp "${{@: -1}}" {tmp_path}/pulled.tar\n')
    ssh = bin_dir / "ssh"
    cap = "" if mark_cap is None else f"\nremote=${{remote//cap=500000000/cap={mark_cap}}}"
    ssh.write_text(
        f"#!/usr/bin/env bash\nremote=${{@: -1}}{cap}\ntee {tmp_path}/stdin | "
        f'PATH={server_bin}:$PATH sh -c "${{remote//\\/var\\/lib\\/hl-recorder/{state}}}"\n'
    )
    for fake in (uv, ssh):
        fake.chmod(0o755)
    env = {**os.environ, **GIT_ISOLATED, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    env.pop("DIRENV_REQUIRED", None)
    result = subprocess.run(
        ["bash", str(SCRIPT), "--pull", str(repo)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    with tarfile.open(tmp_path / "pulled.tar") as tar:
        return result, sorted(tar.getnames())


MARKS = sorted(
    [
        "20261101T100000.001Z_20261101T105959.990Z.jsonl.gz",
        "20261102T090000.001Z_20261102T095959.990Z.jsonl.gz",
        "20261102T110000.001Z_20261102T115959.990Z.jsonl.gz",
        "20261103T100000.001Z_20261103T105959.990Z.jsonl.gz",
        "20261103T100000.001Z_20261103T105959.990Z-2.jsonl.gz",
        "20261103T110000.001Z_20261103T115959.990Z.jsonl.gz",
    ]
)


def pc_has(repo: Path, names: list[str], revoked: tuple[str, ...] = ()) -> None:
    """Pone en el PC las horas del mark `names` y, apartadas por una revocación, `revoked`."""
    archive = repo / "data" / "raw" / "hyperliquid"
    for folder, files in ((archive / "marks", names), (archive / "revoked" / "marks", revoked)):
        folder.mkdir(parents=True, exist_ok=True)
        for name in files:
            (folder / name).write_bytes(b"m")


def mark_names(names: list[str]) -> list[str]:
    """Las horas del mark de unos miembros del tar, sin su directorio."""
    return [n.removeprefix("marks/") for n in names if n.startswith("marks/")]


@pytest.fixture
def state(tmp_path: Path) -> Path:
    """Lo grabado en un servidor falso: una vela, las horas `MARKS` y la hora en curso."""
    state = tmp_path / "state"
    (state / "candles" / "1m").mkdir(parents=True)
    (state / "candles" / "1m" / "20261117T080000Z.json.gz").write_bytes(b"c")
    (state / "marks").mkdir()
    for name in MARKS:
        (state / "marks" / name).write_bytes(b"m")
    (state / "marks-tmp").mkdir()
    (state / "marks-tmp" / "20261117T110000.001Z.42.jsonl").write_bytes(b"t")
    return state


def test_the_first_pull_brings_every_sealed_mark_hour(
    repo: Path, tmp_path: Path, state: Path
) -> None:
    result, names = pull_from(repo, tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert [n for n in names if n.startswith("marks/")] == [f"marks/{n}" for n in MARKS]
    assert "candles/1m/20261117T080000Z.json.gz" in names  # nunca marks-tmp/
    assert "marks" in names  # el directorio, para que la ingesta sepa que lo miró


def test_the_pull_brings_only_the_mark_hours_the_pc_lacks(
    repo: Path, tmp_path: Path, state: Path
) -> None:
    pc_has(repo, [MARKS[0], MARKS[3], MARKS[5]], revoked=(MARKS[1],))
    result, names = pull_from(repo, tmp_path, state)
    assert result.returncode == 0, result.stderr
    # Ni las que tiene ni la revocada, que así no vuelve.
    assert mark_names(names) == [MARKS[2], MARKS[4]]
    sent = (tmp_path / "stdin").read_text().split()
    assert sorted(sent) == sorted(f"marks/{n}" for n in (MARKS[0], MARKS[3], MARKS[5], MARKS[1]))


def test_an_old_hour_from_a_server_clock_behind_still_comes(
    repo: Path, tmp_path: Path, state: Path
) -> None:
    # Con el reloj del servidor atrasado días, una hora nueva lleva un nombre viejo: no hay corte
    # por fecha que la deje fuera. Lo mismo con una del futuro, que no frena a las siguientes.
    pc_has(repo, MARKS + ["20991117T100000.001Z_20991117T105959.990Z.jsonl.gz"])
    old = "20261020T100000.001Z_20261020T105959.990Z.jsonl.gz"
    (state / "marks" / old).write_bytes(b"m")
    result, names = pull_from(repo, tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert mark_names(names) == [old]
    assert "marks" in names


def test_a_name_planted_with_line_breaks_cannot_slip_an_option_into_tar(
    repo: Path, tmp_path: Path, state: Path
) -> None:
    # Un servidor comprometido no gana mucho así (la ingesta rechazaría lo de fuera), pero ops
    # no debe mandar nada de fuera de marks/: aquí, un -T que leería otra lista de archivos.
    # Un nombre no lleva "/": la lista falsa va en la carpeta donde corre tar, y nombra un archivo
    # de fuera por su ruta absoluta.
    secret = tmp_path / "secret.txt"
    secret.write_text("not for the PC")
    (state / "listing").write_text(f"{secret}\n")
    (state / "y.jsonl.gz").write_bytes(b"y")  # que el último trozo también exista: tar no falla
    (state / "marks" / "x\n-Tlisting 5\ny.jsonl.gz").write_bytes(b"m")
    result, names = pull_from(repo, tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert not any("secret" in n for n in names)
    assert "hl-recorder: unexpected name in marks/: marks/x\n-Tlisting 5" in result.stderr
    assert mark_names(names) == MARKS  # las buenas llegan igual


def test_a_name_planted_to_form_a_valid_line_neither_breaks_nor_doubles_the_pull(
    repo: Path, tmp_path: Path, state: Path
) -> None:
    # Una línea suya encaja con el formato: sin el filtro de find, tar buscaría esa hora (que no
    # existe) y saldría con 2, y sin velas; con una que existiera, la traería dos veces.
    ghost = "20261104T100000.001Z_20261104T105959.990Z.jsonl.gz"
    (state / "marks" / f"{ghost} 5\nq.jsonl.gz").write_bytes(b"m")
    (state / "marks" / f"{MARKS[0]} 1\nq.jsonl.gz").write_bytes(b"m")
    result, names = pull_from(repo, tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert mark_names(names) == MARKS
    assert "candles/1m/20261117T080000Z.json.gz" in names
    assert f"hl-recorder: unexpected name in marks/: marks/{ghost} 5\nq.jsonl.gz" in result.stderr
    assert f"hl-recorder: unexpected name in marks/: marks/{MARKS[0]} 1\nq" in result.stderr


def test_the_server_says_so_if_it_sends_no_hour_while_having_more(
    repo: Path, tmp_path: Path, state: Path
) -> None:
    # Sin pipefail en el shell del servidor, un sort roto dejaría el pull en "0 new" sin más.
    pc_has(repo, MARKS[:2])
    result, names = pull_from(repo, tmp_path, state, on_server={"sort": "exit 2"})
    assert mark_names(names) == []
    assert "no mark hour sent, but the server has 6 and the PC 2: check awk and sort" in (
        result.stderr
    )
    # Con todo bien, calla.
    (tmp_path / "server-bin" / "sort").unlink()
    result, _ = pull_from(repo, tmp_path, state)
    assert "no mark hour sent" not in result.stderr


def test_a_big_backlog_comes_in_several_pulls_oldest_first(
    repo: Path, tmp_path: Path, state: Path
) -> None:
    # Con el tope en 2 bytes (cada hora aquí ocupa 1), dos por pull, y el servidor dice cuántas
    # quedan.
    result, names = pull_from(repo, tmp_path, state, mark_cap=2)
    assert result.returncode == 0, result.stderr
    assert mark_names(names) == MARKS[:2]
    assert "4 more mark hours wait for the next --pull (2 now, up to 2 bytes" in result.stderr
    pc_has(repo, MARKS[:2])
    result, names = pull_from(repo, tmp_path, state, mark_cap=2)
    assert mark_names(names) == MARKS[2:4]


def test_the_mark_cap_per_pull_fits_in_the_tar_cap() -> None:
    text = SCRIPT.read_text()
    (marks,) = re.findall(r"^max_mark_bytes=(\d+)$", text, re.MULTILINE)
    assert int(marks) <= recorded.MAX_TAR_BYTES // 2
    assert "cap=$max_mark_bytes" in text


def test_without_the_mark_recorder_the_pull_brings_the_candles(
    repo: Path, tmp_path: Path, state: Path
) -> None:
    shutil.rmtree(state / "marks")
    shutil.rmtree(state / "marks-tmp")
    result, names = pull_from(repo, tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert names == ["candles", "candles/1m", "candles/1m/20261117T080000Z.json.gz"]


def test_a_marks_dir_ops_cannot_list_still_brings_the_candles_and_warns(
    repo: Path, tmp_path: Path, state: Path
) -> None:
    (state / "marks").chmod(0)
    try:
        result, names = pull_from(repo, tmp_path, state)
    finally:
        (state / "marks").chmod(0o755)
    assert result.returncode == 7
    assert "WARNING: ops could not list /var/lib/hl-recorder/marks" in result.stderr
    assert names == ["candles", "candles/1m", "candles/1m/20261117T080000Z.json.gz"]


def test_the_ingests_own_exit_code_wins_over_the_marks_warning(repo: Path, tmp_path: Path) -> None:
    result = record(repo, tmp_path, "--pull", ssh_status=7, uv_status=4)
    assert result.returncode == 4
    assert "WARNING: ops could not list" in result.stderr


def test_a_pull_while_the_server_records_still_ingests(repo: Path, tmp_path: Path) -> None:
    result = record(repo, tmp_path, "--pull", ssh_status=1)  # tar: "file changed as we read it"
    assert result.returncode == 0, result.stderr
    assert "the server was recording while pulling" in result.stderr
    assert "--recorded-tar" in result.stdout


def test_pull_refuses_to_connect_while_blocked(repo: Path, tmp_path: Path) -> None:
    marker = repo / "data" / "raw" / "hyperliquid" / "BLOCKED"
    marker.parent.mkdir(parents=True)
    marker.write_text("2026-11-12T00:00:00Z BLOCKED: a symlink in the tar\n")
    result = record(repo, tmp_path, "--pull")
    assert result.returncode == 6
    assert "a symlink in the tar" in result.stderr
    assert "ssh " not in result.stderr  # ni un toque de llave USB
    assert result.stdout == ""


def test_pull_does_not_connect_while_the_catalog_is_in_use(repo: Path, tmp_path: Path) -> None:
    # Revisor del corrector del paso 4, m-8: con un incubate o una banda leyendo el catálogo, la
    # ingesta se negaría después del ssh; se mira antes, sin gastar el toque de llave USB.
    catalog = repo / "data" / "catalog"
    catalog.mkdir(parents=True)
    with open(catalog / ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_SH)
        result = record(repo, tmp_path, "--pull")
    assert result.returncode == 1
    assert "the catalog is in use" in result.stderr
    assert "ssh " not in result.stderr and result.stdout == ""
    assert record(repo, tmp_path, "--pull").returncode == 0  # suelto, sí


def test_unblock_goes_through_the_same_guards(repo: Path, tmp_path: Path) -> None:
    result = record(repo, tmp_path, "--unblock")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("cayiforge.data.ingest --unblock in " + str(repo))
    git(repo, "switch", "-q", "-c", "feature")
    assert record(repo, tmp_path, "--unblock").returncode == 3


def test_unblock_passes_the_files_to_ignore(repo: Path, tmp_path: Path) -> None:
    one, two = "candles/1m/20261120T081700Z.json.gz", "candles/5m/20261120T081700Z.json.gz"
    result = record(repo, tmp_path, "--unblock", "--ignore", one, "--ignore", two)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith(
        f"cayiforge.data.ingest --unblock --ignore {one} --ignore {two} in {repo}"
    )


def test_each_file_to_ignore_needs_its_own_flag(repo: Path, tmp_path: Path) -> None:
    # M4: sin el segundo --ignore, el archivo se tomaría por el checkout.
    one, two = "candles/1m/20261120T081700Z.json.gz", "candles/5m/20261120T081700Z.json.gz"
    result = record(repo, tmp_path, "--unblock", "--ignore", one, two)
    assert result.returncode == 1
    assert f"each file needs its own --ignore: --ignore {two}" in result.stderr
    assert result.stdout == ""


def test_revoke_goes_through_the_same_guards(repo: Path, tmp_path: Path) -> None:
    result = record(repo, tmp_path, "--revoke-since", "2026-11-20T08:00")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith(
        "cayiforge.data.ingest --revoke-since 2026-11-20T08:00 in " + str(repo)
    )
    git(repo, "switch", "-q", "-c", "feature")
    assert record(repo, tmp_path, "--revoke-since", "2026-11-20").returncode == 3


def test_the_pull_size_cap_is_the_ingests() -> None:
    (cap,) = re.findall(r"^max_tar_bytes=(\d+)$", SCRIPT.read_text(), re.MULTILINE)
    assert int(cap) == recorded.MAX_TAR_BYTES


def test_a_failed_pull_records_nothing(repo: Path, tmp_path: Path) -> None:
    result = record(repo, tmp_path, "--pull", ssh_status=255)
    assert result.returncode == 2
    assert "could not pull" in result.stderr
    assert result.stdout == ""


def test_pull_checks_the_checkout_before_connecting(repo: Path, tmp_path: Path) -> None:
    git(repo, "switch", "-q", "-c", "feature")
    result = record(repo, tmp_path, "--pull")
    assert result.returncode == 3
    assert "ssh " not in result.stderr  # ni un toque de llave USB en vano


@pytest.mark.parametrize("untracked", [False, True])
def test_refuses_uncommitted_data_code(repo: Path, tmp_path: Path, untracked: bool) -> None:
    name = "new.py" if untracked else "ingest.py"
    (repo / "src" / "cayiforge" / "data" / name).write_text("x = 1\n")
    result = record(repo, tmp_path)
    assert result.returncode == 3
    assert "uncommitted changes" in result.stderr
    assert f"src/cayiforge/data/{name}" in result.stderr
    assert result.stdout == ""


def test_refuses_another_branch(repo: Path, tmp_path: Path) -> None:
    git(repo, "switch", "-q", "-c", "feature")
    result = record(repo, tmp_path)
    assert result.returncode == 3
    assert "is on feature, not on main" in result.stderr


def test_refuses_a_worktree(repo: Path, tmp_path: Path) -> None:
    worktree = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "lane", str(worktree))
    result = record(worktree, tmp_path)
    assert result.returncode == 3
    assert "is a worktree" in result.stderr


def test_refuses_an_unallowed_dev_shell(repo: Path, tmp_path: Path) -> None:
    # Con flake.nix o flake.lock sin autorizar, `direnv exec` ejecuta igual, fuera del dev shell.
    result = record(repo, tmp_path, DIRENV_REQUIRED="flake.nix:flake.lock")
    assert result.returncode == 1
    assert "run direnv allow" in result.stderr
    assert "flake.nix:flake.lock" in result.stderr
    assert result.stdout == ""


def test_a_stray_module_in_the_checkout_does_not_shadow_the_ingest(tmp_path: Path) -> None:
    # Lo que hace -P en el script: un pandas.py en la raíz, que el script no vigila, no se importa.
    (tmp_path / "pandas.py").write_text("raise SystemExit('shadowed')\n")
    code = "import pandas; print('real')"
    for flags, expected in ((["-P"], "real"), ([], "shadowed")):
        # Con -c, como con -m, el directorio actual entra primero en sys.path, salvo con -P.
        cmd = [sys.executable, *flags, "-c", code]
        result = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, check=False)
        assert expected in result.stdout + result.stderr
