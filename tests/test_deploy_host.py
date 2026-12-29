"""scripts/deploy-host.sh, la puesta a punto de un servidor desde el PC.

Con un ssh falso que ejecuta la orden en el servidor de juguete (setup_host.py), y un terminal de
verdad (un pty) para las preguntas.
"""

import os
import pty
import re
import select
import subprocess
import time
from pathlib import Path

import pytest

from alarms_host import checkout
from setup_host import ADDED, HARDENING, Server

HOST = "north-root"


@pytest.fixture
def server(tmp_path: Path) -> Server:
    """Un servidor de juguete, recién instalado, antes de la puesta a punto."""
    return Server(tmp_path)


# El servidor: cada conexión, un puerto nuevo. FAKE_SSH dice qué le pasa a cada una: `in`, entra;
# `out`, no entra; `cut`, hace lo que le piden y se corta.
SSH = """
n=$(($(cat "$TOY/connections" 2> /dev/null || echo 0) + 1))
echo "$n" > "$TOY/connections"
printf '%s\\n' "$*" >> "$TOY/ssh.log"
read -r -a what <<< "$FAKE_SSH"
case ${what[n - 1]} in
  out) cat > /dev/null; echo "Permission denied (publickey)." >&2; exit 255 ;;
esac
# El sshd-session del que cuelga la orden: acaba de empezar.
read -r now _ < "$H/proc/uptime"
now=$((${now%.*} + 10))
echo "$now.00 5.00" > "$H/proc/uptime"
session='mkdir -p "$H/proc/$$"; echo sshd-session > "$H/proc/$$/comm"; '
session+='printf "%s (sshd-session) S 1 '"$(printf '0 %.0s' {1..17})$((now * 100 - 100))"' 0\\n" $$'
session+=' > "$H/proc/$$/stat"; '
if [[ ${FAKE_BUSY:-} == "$n" ]]; then  # otro setup.sh sigue en marcha
  exec 8>> "$H/var/lib/cayi-host/lock"
  flock 8
fi
PATH=$TOY/bin:$PATH SSH_CONNECTION="192.0.2.1 $((6000 + n)) 192.0.2.7 22" \\
  bash -c "$session${*: -1}"
code=$?
if [[ ${what[n - 1]} == cut ]]; then exit 255; fi
exit "$code"
"""


@pytest.fixture
def repo(tmp_path: Path, server: Server) -> Path:
    """Un repo de juguete cuyo origin/main tiene el server/host del servidor de juguete."""
    script = checkout(tmp_path / "repo", "deploy-host.sh", HOST)
    server.write("proc/uptime", "1000.00 5.00\n")
    folder = script.parents[1]
    (folder / "server").mkdir()
    server.code.rename(folder / "server/host")
    ssh = tmp_path / "pc/ssh"
    ssh.parent.mkdir()
    ssh.write_text(f"#!/usr/bin/env bash\n{SSH}")
    ssh.chmod(0o755)
    git = ["git", "-C", str(folder), "-c", "user.name=x", "-c", "user.email=x@example.com"]
    for order in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"],
                  ["update-ref", "refs/remotes/origin/main", "HEAD"]):  # fmt: skip
        subprocess.run([*git, *order], env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"},
                       check=True)  # fmt: skip
    return script


def deploy(
    server: Server, script: Path, *args: str, typed: str = "", ssh: str = "in in", **extra: str
) -> tuple[int, str]:
    """Lanza deploy-host.sh en un terminal de verdad (un pty) y teclea una letra por pregunta."""
    toy = script.parents[2]
    env = {**server.env(5000, **extra), "TOY": str(toy), "FAKE_SSH": ssh,
           "PATH": f"{toy}/pc:{os.environ['PATH']}"}  # fmt: skip
    env.pop("SSH_CONNECTION")
    main, side = pty.openpty()
    process = subprocess.Popen(["bash", str(script), *args], env=env, stdin=side, stdout=side,
                               stderr=side, start_new_session=True)  # fmt: skip
    os.close(side)
    said, answers, end = b"", list(typed), time.monotonic() + 60
    while time.monotonic() < end:
        if not select.select([main], [], [], 0.2)[0]:
            continue
        try:
            chunk = os.read(main, 65536)
        except OSError:  # el otro lado se cerró: ha acabado
            break
        said += chunk
        if said.endswith(b"[y/N] "):
            os.write(main, (answers.pop(0) + "\n").encode())
    code = process.wait(timeout=10)
    os.close(main)
    assert answers == [], said.decode()
    return code, said.decode().replace("\r\n", "\n")


def connections(script: Path) -> int:
    """Cuántas veces se conectó: los toques de llave."""
    count = script.parents[2] / "connections"
    return int(count.read_text()) if count.exists() else 0


def test_one_order_and_two_touches(server: Server, repo: Path) -> None:
    code, said = deploy(server, repo, "--host", HOST, "--reboot-at", "05:30", typed="y")
    assert code == 0, said
    assert connections(repo) == 2
    assert "deploy: touches: one now. If sshd changes, another one" in said
    assert said.count("connecting to north-root: touch the key") == 2
    assert said.index("touches: one now") < said.index("go ahead on north-root?")
    assert server.conf.read_text() == HARDENING + ADDED
    assert server.fire() == -1
    # Otra vez: un toque, y nada cambia.
    code, said = deploy(server, repo, "--host", HOST, typed="y", ssh="- - in")
    assert code == 0 and "Nothing to change" in said
    assert connections(repo) == 3
    # Mirar no pregunta.
    code, said = deploy(server, repo, "--host", HOST, "check", ssh="- - - in")
    assert code == 0 and "[y/N]" not in said
    # Las órdenes que da valen también en fish: ni $, ni asignaciones, ni comillas.
    orders = re.findall(r"scripts/deploy-host\.sh .*", said + deploy(
        server, repo, "--host", HOST, typed="n", ssh="")[1])  # fmt: skip
    assert orders and all(re.fullmatch(r"[A-Za-z0-9 ./:-]+", o) for o in orders), orders


def test_a_second_connection_that_does_not_get_in_confirms_nothing(
    server: Server, repo: Path
) -> None:
    code, said = deploy(server, repo, "--host", HOST, typed="yn", ssh="in out")
    assert code == 1 and "did not get in, or was cut. NOT confirmed" in said
    assert "Ready" not in said and "nothing left to do" not in said
    assert server.fire() == 0
    assert server.conf.read_text() == HARDENING


def test_a_missed_touch_can_be_tried_again(server: Server, repo: Path) -> None:
    code, said = deploy(server, repo, "--host", HOST, typed="yy", ssh="in out in")
    assert code == 0, said
    assert connections(repo) == 3 and server.fire() == -1


def test_a_first_connection_that_is_cut_confirms_nothing(server: Server, repo: Path) -> None:
    code, said = deploy(server, repo, "--host", HOST, typed="y", ssh="cut")
    assert code == 1 and "puts it back as it was by itself, in 5" in said
    assert connections(repo) == 1
    assert server.fire() == 0


def test_a_confirmation_the_server_refuses_is_not_ready(server: Server, repo: Path) -> None:
    code, said = deploy(
        server, repo, "--host", HOST, typed="y", FAKE_FAIL="systemctl disable --now cayi-sshd-undo"
    )
    assert code == 1 and "it is NOT confirmed: north-root puts it back" in said
    assert "Ready" not in said and "nothing left to do" not in said


@pytest.mark.parametrize("why", ["pending", "busy"])
def test_whatever_the_second_answer_is_it_says_that_sshd_may_go_back(
    server: Server, repo: Path, why: str
) -> None:
    # H9: solo lo decía si el servidor se negaba (11), y no con otra cosa pendiente (1) ni con el
    # candado cogido (2).
    if why == "pending":
        server.listen("/usr/sbin/master")
        code, said = deploy(server, repo, "--host", HOST, typed="y")
    else:
        code, said = deploy(server, repo, "--host", HOST, typed="y", FAKE_BUSY="2")
        assert "another setup.sh is still working" in said
        assert server.fire() == 0
    assert code == (1 if why == "pending" else 2)
    assert "unless it says above that the change of sshd stays, it is NOT confirmed" in said


@pytest.mark.parametrize(
    ("args", "typed", "code", "why"),
    [
        (["--host", HOST], "n", 1, "deploy: cancelled"),
        (["--reboot-at", "05:30"], "", 2, "which server?"),
        (["--host", HOST, "--reboot-at", "25:00"], "", 2, "is not an hour"),
        (["--host", HOST, "--reboot-at", "05:30", "check"], "", 2, "usage: "),
        (["--host", "-oProxyCommand=x"], "", 2, "is not an ssh host alias"),
        (["--host", "unknown-root"], "", 2, "is not one of the servers"),
        (["--host", HOST, "install"], "", 2, "usage: "),
        (["--host"], "", 2, "usage: "),
    ],
)
def test_nothing_is_sent_without_a_clear_order(
    server: Server, repo: Path, args: list[str], typed: str, code: int, why: str
) -> None:
    found, said = deploy(server, repo, *args, typed=typed)
    assert found == code and why in said
    assert connections(repo) == 0
