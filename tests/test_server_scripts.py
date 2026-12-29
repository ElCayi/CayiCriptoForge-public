"""Los scripts de root del servidor (server/hl-recorder), en lo que se puede probar sin root."""

import gzip
import hashlib
import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from alarms_host import checkout

SERVER = Path(__file__).resolve().parents[1] / "server" / "hl-recorder"
IGNORE_PIPE = "\ntrap '' PIPE\n"


@pytest.mark.parametrize("ignored", [True, False])
def test_install_rolls_back_when_the_connection_is_cut(ignored: bool) -> None:
    # Con la conexión cortada, la siguiente escritura de bash da SIGPIPE, que lo mata sin pasar
    # por la vuelta atrás. Se ejecuta la cabecera real de install.sh, con una trampa de ERR como
    # la suya y la salida cortada tras la primera línea; sin el `trap '' PIPE`, para ver que la
    # prueba distingue.
    text = (SERVER / "install.sh").read_text()
    header = text[: text.index(IGNORE_PIPE) + len(IGNORE_PIPE)]
    if not ignored:
        header = header.replace(IGNORE_PIPE, "\n")
    body = "trap 'echo rolled back >&2; exit 1' ERR\necho one\nsleep 0.5\necho two\n"
    result = subprocess.run(
        ["bash", "-c", f"bash -c {shlex.quote(header + body)} | head -n 1"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.stdout == "one\n"
    assert ("rolled back" in result.stderr) == ignored


def test_the_reader_check_runs_from_the_root_directory(tmp_path: Path) -> None:
    # runuser se queda en la carpeta de quien lo lanza, la de root, que ops no puede abrir, y find
    # avisaba "Failed to restore initial working directory: /root". Se ejecuta el paso 7 real con
    # un runuser falso que apunta desde dónde corre cada orden, lanzado desde otra carpeta.
    text = (SERVER / "install.sh").read_text()
    step = text[text.index('echo "== 7.') : text.index('echo "== 8.')]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cwd_log = tmp_path / "cwd.log"
    runuser = bin_dir / "runuser"
    # Se salta "-u ops --" y ejecuta el resto.
    runuser.write_text(f'#!/usr/bin/env bash\necho "$PWD" >> {cwd_log}\nshift 3\nexec "$@"\n')
    runuser.chmod(0o755)
    state = tmp_path / "state"
    recorded = state / "candles" / "1m" / "20261112T001700Z.json.gz"
    recorded.parent.mkdir(parents=True)
    recorded.write_bytes(gzip.compress(b"[]"))
    sealed = state / "marks" / "20261115T180000.123Z_20261115T185959.876Z.jsonl.gz"
    sealed.parent.mkdir()
    sealed.write_bytes(gzip.compress(b'{"t":1}\n'))
    root_home = tmp_path / "root"
    root_home.mkdir()
    result = subprocess.run(
        ["bash", "-c", f"set -euo pipefail\nstate={shlex.quote(str(state))}\nreader=ops\n{step}"],
        cwd=root_home,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[1:] == [f"ok: {recorded}", f"ok: {sealed}"]
    assert cwd_log.read_text().splitlines() == ["/"] * 4  # find y gzip -t, en cada carpeta


DEPLOY = SERVER.parents[1] / "scripts" / "deploy-hl-recorder.sh"
ROOT_HOST = "south-cayi-root"  # su host si no se dice otro
URL = "https://hc-ping.com/0f5c2a6e-1b2c-4d3e-8f90-123456789abc"


def deploy_healthcheck(tmp_path: Path, typed: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Lanza `deploy-hl-recorder.sh healthcheck [args]` tecleando `typed`, con un ssh falso.

    El ssh falso guarda en `tmp_path` sus argumentos (`args`) y lo que recibe por la entrada
    (`stdin`).
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > {tmp_path}/args\ncat > {tmp_path}/stdin\n'
    )
    ssh.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", str(checkout(tmp_path / "repo", DEPLOY.name, ROOT_HOST)), "healthcheck", *args],
        input=typed,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_healthcheck_url_travels_only_on_stdin(tmp_path: Path) -> None:
    result = deploy_healthcheck(tmp_path, f"{URL}\ny\n")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "stdin").read_text() == f"HL_RECORDER_HEALTHCHECK_URL={URL}\n"
    args = (tmp_path / "args").read_text()
    assert args.startswith("-F\nssh/config\nsouth-cayi-root\n")
    assert URL not in args  # ni en el comando remoto ni, por tanto, en /proc o un historial
    assert "umask 077" in args
    assert URL not in result.stdout + result.stderr


def test_the_mark_check_gets_its_own_file_and_restarts_the_mark_recorder(tmp_path: Path) -> None:
    result = deploy_healthcheck(tmp_path, f"{URL}\ny\n", "mark")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "stdin").read_text() == f"HL_MARK_RECORDER_HEALTHCHECK_URL={URL}\n"
    args = (tmp_path / "args").read_text()
    assert URL not in args
    assert "> /etc/hl-recorder/.mark-healthcheck.env.new" in args
    assert "systemctl restart hl-mark-recorder.service" in args
    assert "hl-recorder.service" not in args.replace("hl-mark-recorder.service", "")


@pytest.mark.parametrize("typed", ["https://evil.example/abc\ny\n", f"{URL}\nn\n"])
def test_a_wrong_url_or_a_no_sends_nothing(tmp_path: Path, typed: str) -> None:
    result = deploy_healthcheck(tmp_path, typed)
    assert result.returncode != 0
    assert not (tmp_path / "args").exists()


def deploy_install(tmp_path: Path, since: str, server_has: str) -> subprocess.CompletedProcess[str]:
    """Lanza `deploy-hl-recorder.sh install` desde un repo cuyo origin/main tiene `since`.

    El ssh falso ejecuta el comando remoto aquí, con el estado del servidor en `tmp_path/state`
    (`server_has`: "nothing", "empty dirs" de una primera instalación fallida, o "recordings"),
    y un install.sh que solo dice que instaló.
    """
    repo = tmp_path / "repo"
    checkout(repo, DEPLOY.name, ROOT_HOST)
    (repo / "server" / "hl-recorder").mkdir(parents=True)
    (repo / "server" / "hl-recorder" / "install.sh").write_text('echo "installed $1"\n')
    (repo / "src" / "cayiforge" / "data").mkdir(parents=True)
    (repo / "src" / "cayiforge" / "data" / "recorded.py").write_text(
        f'RECORDING_SINCE = pd.Timestamp("{since}", tz="UTC")\n'
    )
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    commit = ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x"]
    origin = ["update-ref", "refs/remotes/origin/main", "HEAD"]
    for command in (["init", "-q"], ["add", "."], commit, origin):
        subprocess.run(["git", "-C", str(repo), *command], env=env, check=True)
    state = tmp_path / "state"
    if server_has != "nothing":
        (state / "candles" / "1m").mkdir(parents=True)
    if server_has == "recordings":
        (state / "candles" / "1m" / "20261112T001700Z.json.gz").write_bytes(b"")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(
        "#!/usr/bin/env bash\nremote=${@: -1}\n"
        f'exec bash -c "${{remote//\\/var\\/lib\\/hl-recorder/{state}}}"\n'
    )
    ssh.chmod(0o755)
    return subprocess.run(
        ["bash", str(repo / "scripts" / "deploy-hl-recorder.sh"), "install"],
        input="y\n",
        env={**env, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )


def utc_day(days_ago: int) -> str:
    return subprocess.run(
        ["date", "-u", "-d", f"{days_ago} days ago", "+%F"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.mark.parametrize(
    "days_ago, server_has, installs",
    [(2, "nothing", False), (2, "empty dirs", False), (2, "recordings", True),
     (1, "nothing", True), (0, "nothing", True)],
    ids=["first, old floor", "after a failed first, old floor", "update, old floor",
         "first, yesterday", "first, today"],
)  # fmt: skip
def test_the_first_install_needs_a_recent_recording_since(
    tmp_path: Path, days_ago: int, server_has: str, installs: bool
) -> None:
    # Con un suelo viejo, un servidor comprometido podría rellenar lo que ya salió de la ventana
    # de la API (en 1m, el hueco del 2026-11-08) con velas falsas cuadradas solo contra 5m.
    result = deploy_install(tmp_path, utc_day(days_ago), server_has)
    assert ("installed " in result.stdout) == installs, result.stderr
    if not installs:
        assert result.returncode == 3
        assert "first install, but RECORDING_SINCE in origin/main is" in result.stderr


# --- uninstall --purge y el mark que solo vive en el servidor ----------------------------------

needs_root_namespace = pytest.mark.skipif(
    subprocess.run(["unshare", "-r", "true"], capture_output=True, check=False).returncode != 0,
    reason="needs unshare -r (a user namespace) to run uninstall.sh as root",
)
SEALED = "20261115T180000.123Z_20261115T185959.876Z.jsonl.gz"


def server_dirs(tmp_path: Path) -> dict[str, Path]:
    """Las rutas de uninstall.sh, dentro de `tmp_path`, con un grabador instalado y su mark."""
    paths = {
        "base": tmp_path / "opt",
        "units": tmp_path / "units",
        "state": tmp_path / "state",
        "config": tmp_path / "etc",
        "stamp": tmp_path / "timers" / "stamp-hl-recorder.timer",
    }
    for key in ("base", "units", "config"):
        paths[key].mkdir()
    (paths["state"] / "candles" / "1m").mkdir(parents=True)
    (paths["state"] / "candles" / "1m" / "20261112T001700Z.json.gz").write_bytes(b"c")
    (paths["state"] / "marks").mkdir()
    (paths["state"] / "marks" / SEALED).write_bytes(b"sealed hour")
    (paths["state"] / "marks-tmp").mkdir()
    return paths


def uninstall_text(paths: dict[str, Path]) -> str:
    """uninstall.sh con sus rutas cambiadas por las de `paths`."""
    text = (SERVER / "uninstall.sh").read_text()
    for key, path in paths.items():
        text, n = re.subn(rf"^{key}=\S+", f"{key}={path}", text, count=1, flags=re.MULTILINE)
        assert n == 1, key
    return text


def fake_systemctl(tmp_path: Path) -> Path:
    """Un systemctl que apunta sus llamadas en `tmp_path/systemctl.log` y lo da todo por activo."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(
        f'#!/usr/bin/env bash\necho "$*" >> {tmp_path}/systemctl.log\n'
        "if [[ $1 == is-enabled ]]; then echo enabled; fi\n"
    )
    systemctl.chmod(0o755)
    return bin_dir


def pc_list(*files: tuple[str, bytes]) -> str:
    """Una lista como la que manda el PC: `<sha256>  marks/<nombre>`, una por línea."""
    return "".join(f"{hashlib.sha256(data).hexdigest()}  marks/{name}\n" for name, data in files)


def uninstall(
    tmp_path: Path, paths: dict[str, Path], *args: str, fakes: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Ejecuta el uninstall.sh de verdad como root de un espacio de usuarios, con `args`.

    :param fakes: órdenes falsas más (nombre: cuerpo del script de bash), además de systemctl.
    """
    script = tmp_path / "uninstall.sh"
    script.write_text(uninstall_text(paths))
    bin_dir = fake_systemctl(tmp_path)
    for name, body in (fakes or {}).items():
        (bin_dir / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (bin_dir / name).chmod(0o755)
    return subprocess.run(
        ["unshare", "-r", "bash", str(script), *args],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )


@needs_root_namespace
def test_purge_removes_the_data_when_the_pc_has_every_mark_hour(tmp_path: Path) -> None:
    paths = server_dirs(tmp_path)
    listing = tmp_path / "pc-marks.sha256"
    listing.write_text(pc_list((SEALED, b"sealed hour"), ("20261101T000000.000Z_x.jsonl.gz", b"")))
    result = uninstall(tmp_path, paths, "--purge", "--pc-marks", str(listing))
    assert result.returncode == 0, result.stderr
    assert not paths["state"].exists() and not paths["config"].exists()


@needs_root_namespace
@pytest.mark.parametrize(
    "case", ["missing", "changed", "the hour in course", "no list", "nested", "many"]
)
def test_purge_refuses_while_a_mark_hour_is_not_on_the_pc(tmp_path: Path, case: str) -> None:
    paths = server_dirs(tmp_path)
    marks, files = paths["state"] / "marks", [(SEALED, b"sealed hour")]
    if case == "missing":
        files = []
    elif case == "changed":
        files = [(SEALED, b"another hour")]
    elif case == "the hour in course":
        (paths["state"] / "marks-tmp" / "20261115T190000.001Z.42.jsonl").write_bytes(b"{}\n")
    elif case == "nested":
        (marks / "old").mkdir()
        (marks / "old" / SEALED).write_bytes(b"sealed hour")
    elif case == "many":  # más de las 20 que enseña
        for k in range(25):
            (marks / f"20261116T{k:02d}0000.000Z_x.jsonl.gz").write_bytes(b"not pulled")
    listing = tmp_path / "pc-marks.sha256"
    if case != "no list":
        listing.write_text(pc_list(*files))
    result = uninstall(tmp_path, paths, "--purge", "--pc-marks", str(listing))
    assert result.returncode == 1
    assert "not purging" in result.stderr or "cannot compare" in result.stderr
    assert "record-hyperliquid.sh --pull" in result.stderr or case == "no list"
    if case == "many":
        assert result.stderr.count("_x.jsonl.gz") == 20
    assert (marks / SEALED).read_bytes() == b"sealed hour"  # nada borrado
    assert paths["base"].exists() and paths["config"].exists()
    # Los grabadores vuelven a como estaban.
    calls = (tmp_path / "systemctl.log").read_text()
    assert "enable --now hl-recorder.timer" in calls
    assert "enable --now hl-mark-recorder.service" in calls


@needs_root_namespace
def test_purge_can_lose_the_mark_on_purpose(tmp_path: Path) -> None:
    paths = server_dirs(tmp_path)
    (paths["state"] / "marks-tmp" / "20261115T190000.001Z.42.jsonl").write_bytes(b"{}\n")
    result = uninstall(tmp_path, paths, "--purge", "--lose-unpulled-marks")
    assert result.returncode == 0, result.stderr
    assert not paths["state"].exists()
    assert "deleting 2 mark files without comparing them with the PC" in result.stdout


@needs_root_namespace
def test_purge_says_so_when_it_cannot_compare(tmp_path: Path) -> None:
    paths = server_dirs(tmp_path)
    listing = tmp_path / "pc-marks.sha256"
    listing.write_text(pc_list((SEALED, b"sealed hour")))
    broken = {"sha256sum": "exit 1"}
    result = uninstall(tmp_path, paths, "--purge", "--pc-marks", str(listing), fakes=broken)
    assert result.returncode == 1
    assert "cannot compare the mark with the PC's copy; nothing removed" in result.stderr
    assert (paths["state"] / "marks" / SEALED).exists()
    assert "enable --now hl-mark-recorder.service" in (tmp_path / "systemctl.log").read_text()


def with_user(tmp_path: Path) -> dict[str, str]:
    """Órdenes falsas con las que el usuario hl-recorder existe hasta que userdel lo quita.

    runuser ejecuta lo que va tras "-u <usuario> --". uninstall.sh solo pregunta a id por él.
    """
    gone = tmp_path / "userdel"
    return {
        "id": f'[[ $* == "-u hl-recorder" && ! -e {gone} ]] && echo 999',
        "runuser": 'shift 3\nexec "$@"',
        "userdel": f"touch {gone}",
    }


@needs_root_namespace
def test_uninstall_seals_what_the_mark_recorder_left_in_marks_tmp(tmp_path: Path) -> None:
    paths = server_dirs(tmp_path)
    (paths["base"] / "current").mkdir()
    (paths["base"] / "current" / "hl_mark_recorder.py").write_text(
        (SERVER / "hl_mark_recorder.py").read_text()
    )
    left = paths["state"] / "marks-tmp" / "20261115T190000.001Z.42.jsonl"
    left.write_bytes(b'{"t":1794769200001,"mark":"1"}\n')
    result = uninstall(tmp_path, paths, fakes=with_user(tmp_path))
    assert result.returncode == 0, result.stderr
    assert list((paths["state"] / "marks-tmp").iterdir()) == []
    sealed = sorted(p.name for p in (paths["state"] / "marks").iterdir())
    assert sealed == [SEALED, "20261115T190000.001Z_20261115T190000.001Z.jsonl.gz"]
    assert "WARNING" not in result.stderr


@needs_root_namespace
def test_uninstall_warns_when_marks_tmp_cannot_be_sealed(tmp_path: Path) -> None:
    paths = server_dirs(tmp_path)  # sin el código del grabador en $base/current
    (paths["state"] / "marks-tmp" / "20261115T190000.001Z.42.jsonl").write_bytes(b"{}\n")
    result = uninstall(tmp_path, paths, fakes=with_user(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "marks-tmp is not empty, and the PC never pulls it" in result.stderr
    assert (paths["state"] / "marks-tmp" / "20261115T190000.001Z.42.jsonl").exists()


@pytest.mark.parametrize(
    "args",
    [["--purge"], ["--pc-marks", "x"], ["--lose-unpulled-marks"], ["--purge", "--pc-marks"]],
)
def test_purge_needs_the_pcs_list_or_the_explicit_flag(tmp_path: Path, args: list[str]) -> None:
    # Antes de mirar si es root: no toca nada.
    script = tmp_path / "uninstall.sh"
    script.write_text(uninstall_text(server_dirs(tmp_path)))
    result = subprocess.run(["bash", str(script), *args], capture_output=True, text=True)
    assert result.returncode == 2 and "run it as root" not in result.stderr
    assert (tmp_path / "state" / "marks" / SEALED).exists()


def deploy_purge(
    tmp_path: Path, *args: str, unpulled: str = "", typed: str | None = "PURGE\n"
) -> subprocess.CompletedProcess[str]:
    """Lanza `deploy-hl-recorder.sh uninstall --purge [args]` desde un repo con mark en el PC.

    El PC tiene SEALED en `marks/` y otra hora apartada por una revocación; el servidor, SEALED y
    `unpulled`, si se da. Su origin/main lleva el uninstall.sh de verdad con las rutas de
    `server_dirs`, y el ssh falso ejecuta el comando remoto aquí, como root de un espacio de
    usuarios. `typed` es lo que se teclea; None, sin terminal (la entrada cerrada).
    """
    paths = server_dirs(tmp_path)
    if unpulled:
        (paths["state"] / "marks" / unpulled).write_bytes(b"not pulled")
    repo = tmp_path / "repo"
    checkout(repo, DEPLOY.name, ROOT_HOST)
    (repo / "server" / "hl-recorder").mkdir(parents=True)
    (repo / "server" / "hl-recorder" / "uninstall.sh").write_text(uninstall_text(paths))
    (repo / "server" / "hl-recorder" / "install.sh").write_text("")
    archive = repo / "data" / "raw" / "hyperliquid"
    (archive / "marks").mkdir(parents=True)
    (archive / "marks" / SEALED).write_bytes(b"sealed hour")
    (archive / "revoked" / "marks").mkdir(parents=True)
    (archive / "revoked" / "marks" / "20261101T000000.000Z_x.jsonl.gz").write_bytes(b"revoked")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    commit = ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x"]
    origin = ["update-ref", "refs/remotes/origin/main", "HEAD"]
    for command in (["init", "-q"], ["add", "scripts", "server"], commit, origin):
        subprocess.run(["git", "-C", str(repo), *command], env=env, check=True)
    bin_dir = fake_systemctl(tmp_path)
    ssh = bin_dir / "ssh"
    ssh.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > {tmp_path}/args\n'
        'exec unshare -r bash -c "${@: -1}"\n'
    )
    ssh.chmod(0o755)
    return subprocess.run(
        ["bash", str(repo / "scripts" / "deploy-hl-recorder.sh"), "uninstall", "--purge", *args],
        input=typed,
        stdin=subprocess.DEVNULL if typed is None else None,
        env={**env, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )


@needs_root_namespace
def test_deploy_sends_what_the_pc_has_and_the_server_compares_it(tmp_path: Path) -> None:
    result = deploy_purge(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "the PC has 2 mark files" in result.stdout
    assert "is in the backup of this PC" in result.stdout
    assert "pc-marks.sha256" in (tmp_path / "args").read_text()
    assert not (tmp_path / "state").exists()


@needs_root_namespace
def test_deploy_purge_stops_on_a_mark_hour_the_pc_lacks(tmp_path: Path) -> None:
    other = "20261115T190000.001Z_20261115T195959.999Z.jsonl.gz"
    result = deploy_purge(tmp_path, unpulled=other)
    assert result.returncode == 1
    assert f"marks/{other}" in result.stderr and "not purging" in result.stderr
    assert (tmp_path / "state" / "marks" / other).exists()
    # Con la bandera, a propósito, sí.
    (tmp_path / "again").mkdir()
    lost = deploy_purge(tmp_path / "again", "--lose-unpulled-marks", unpulled=other)
    assert lost.returncode == 0, lost.stderr
    assert not (tmp_path / "again" / "state").exists()


@needs_root_namespace
@pytest.mark.parametrize("typed", ["y\n", "purge\n", "PURGE NOW\n", None])
@pytest.mark.parametrize("lose", [False, True])
def test_purge_needs_purge_typed_or_deletes_nothing(
    tmp_path: Path, typed: str | None, lose: bool
) -> None:
    # Pur-a: una `y` no basta.
    args = ["--lose-unpulled-marks"] if lose else []
    result = deploy_purge(tmp_path, *args, typed=typed)
    assert result.returncode == 1
    assert "deploy: nothing purged" in result.stdout
    assert not (tmp_path / "args").exists()  # ni se conectó
    assert (tmp_path / "state" / "marks" / SEALED).exists()
