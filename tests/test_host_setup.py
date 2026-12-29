"""La puesta a punto de un servidor nuevo, server/host/setup.sh, en uno de juguete (setup_host.py).

Corre entero, cortado en cada punto donde podría dejar a alguien sin entrar, y con cada orden que
mira dejando de contestar. Desde el PC, tests/test_deploy_host.py.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

from setup_host import ADDED, HARDENING, KEYS, Server

ROOT = Path(__file__).resolve().parents[1]
TIMER = "cayi-sshd-undo.timer"
# Lo que cambia algo: nada de esto en una pasada que solo mira.
CHANGES = re.compile(r"apt-get (?!-s )|systemctl (?!is-|show )|runuser -u \S+ -- (?!head )", re.M)


@pytest.fixture
def server(tmp_path: Path) -> Server:
    """Un servidor de juguete, recién instalado, antes de la puesta a punto."""
    return Server(tmp_path)


def done(server: Server) -> None:
    """Lo deja todo hecho y confirmado."""
    assert server.setup("apply", "--reboot-at", "05:30")[0] == 10
    code, said = server.setup("confirm", port=5002)
    assert code == 0, said


def test_the_first_time_it_does_everything_and_a_new_connection_confirms_it(
    server: Server,
) -> None:
    keys = server.read("root/.ssh/authorized_keys")
    code, said = server.setup("apply", "--reboot-at", "05:30")
    assert code == 10 and "Broken pipe" not in said, said
    assert "Ready" not in said
    for line in ("ok: packages: python3-venv", "ok: zram: /dev/zram0, 979 MiB",
                 "ok: reboot: at 05:30 in Madrid", "ok: port 25: nothing listens",
                 "WAITING: "):  # fmt: skip
        assert f"\n{line}" in said, said
    assert "\nok: sshd" not in said
    assert server.conf.read_text() == HARDENING + ADDED == server.read("sshd-running")[:-27]
    timer = (server.units / "cayi-host-reboot.timer").read_text()
    assert "\nOnCalendar=*-*-* 05:30:00 Europe/Madrid\n" in timer
    assert (server.root / "enabled/cayi-host-reboot.timer").exists()
    # La vuelta atrás ya estaba en marcha cuando sshd leyó el cambio, y sobrevive a un reinicio.
    calls = server.calls()
    armed = calls.index(f"systemctl is-enabled {TIMER}")
    assert armed < calls.index("sshd -t", armed) < calls.index("systemctl reload ssh.service")
    assert (server.root / "enabled" / TIMER).exists()
    assert "WantedBy=timers.target" in (server.units / TIMER).read_text()
    assert "OnActiveSec=5min" in (server.units / TIMER).read_text()

    code, said = server.setup("confirm", port=5002)
    assert code == 0, said
    assert "ok: sshd: this new connection got in" in said
    assert "ok: sshd: for root ops, only keys" in said
    assert server.fire() == -1  # nada que deshacer
    assert not server.undo.exists() and not (server.units / TIMER).exists()
    assert server.conf.read_text() == HARDENING + ADDED
    assert server.read("root/.ssh/authorized_keys") == keys


def test_the_second_time_it_changes_nothing(server: Server) -> None:
    done(server)
    before = server.files()
    code, said = server.setup("apply", port=5003)
    assert (code, "Nothing to change" in said) == (0, True), said
    assert CHANGES.search("\n".join(server.calls())) is None
    assert server.files() == before
    assert server.setup("apply", "--reboot-at", "05:30", port=5004)[0] == 0
    assert server.files() == before


def test_check_only_looks(server: Server) -> None:
    before = server.files()
    code, said = server.setup("check")
    assert code == 1 and "Broken pipe" not in said
    assert said.count("\nTODO: ") == 5 and "\nMISSING, BUT NOT AN ERROR: no hour" in said
    assert CHANGES.search("\n".join(server.calls())) is None
    assert server.files() == before
    done(server)
    code, said = server.setup("check", port=5003)
    assert code == 0, said
    # Lo que espera confirmación tampoco lo confirma mirar.
    server.conf.write_text(HARDENING)
    server.sshd_reads()
    assert server.setup("apply", port=5004)[0] == 10
    assert server.setup("check", port=5005)[0] == 1
    assert server.fire() == 0


# --- Los cortes: siempre se entra, y repetir acaba lo que falte ------------------------------


@pytest.mark.parametrize(
    "kill",
    [
        "systemctl daemon-reload",  # aún sin programar
        f"systemctl enable {TIMER}",
        f"systemctl restart {TIMER}",
        f"systemctl is-active {TIMER}",
        "sshd -t",
        "systemctl reload ssh.service",
    ],
)
def test_cut_before_sshd_reads_the_change(server: Server, kill: str) -> None:
    server.setup("apply", "--reboot-at", "05:30")
    assert server.fire() == 0
    code, _ = server.setup("apply", port=5002, FAKE_KILL=kill)
    assert code == -9
    # El sshd que corre no ha visto el cambio; y si estaba en el disco, vuelve solo.
    assert "AuthenticationMethods" not in server.read("sshd-running")
    if server.conf.read_text() != HARDENING:
        assert (server.root / "enabled" / TIMER).exists()
        again = server.setup("confirm", port=5003)
        assert again[0] == 11 and "cut before sshd read it" in again[1]
    # O se repite: deshace lo que quedó a medias y lo hace entero.
    code, said = server.setup("apply", port=5004)
    assert code == 10, said
    assert server.conf.read_text() == HARDENING + ADDED
    assert server.setup("confirm", port=5005)[0] == 0


def test_cut_with_the_change_on_disk_goes_back_by_itself(server: Server) -> None:
    assert server.setup("apply", FAKE_KILL="systemctl reload ssh.service")[0] == -9
    assert server.conf.read_text() == HARDENING + ADDED
    assert server.fire() == 0
    assert server.conf.read_text() == HARDENING
    assert server.fire() == -1


def test_cut_after_sshd_reads_the_change_the_next_run_confirms_it(server: Server) -> None:
    # Muere al mirar de nuevo: sshd ya corre con el cambio y nadie ha confirmado.
    first = "systemctl show -p NextElapseUSecRealtime"
    code, _ = server.setup("apply", "--reboot-at", "05:30", FAKE_KILL=first)
    assert code == -9
    assert "AuthenticationMethods publickey" in server.read("sshd-running")
    assert (server.root / "enabled" / TIMER).exists()
    # La siguiente pasada es una conexión nueva: es la prueba.
    code, said = server.setup("apply", port=5002)
    assert code == 0, said
    assert "this new connection got in" in said
    assert server.fire() == -1


def test_with_the_connection_cut_apt_finishes_and_sshd_is_not_touched(server: Server) -> None:
    server.setup("apply", CUT="1")
    assert "python3-venv manual" in server.read("dpkg")
    assert not (server.root / "half-installed").exists()
    assert "/dev/zram0" in server.read("proc/swaps")
    assert server.conf.read_text() == HARDENING
    assert "systemctl reload ssh.service" not in server.calls()


def test_without_a_new_connection_it_goes_back(server: Server) -> None:
    assert server.setup("apply")[0] == 10
    assert server.fire() == 0
    assert server.conf.read_text() == HARDENING
    assert server.read("sshd-running").startswith(HARDENING + "PasswordAuthentication yes")
    assert not (server.units / TIMER).exists() and not (server.root / "enabled" / TIMER).exists()
    # Quien confirma tarde se entera, y repetirlo vuelve a intentarlo.
    code, said = server.setup("confirm", port=5002)
    assert code == 1
    assert "note: a change of sshd was undone on " in said and "\nTODO: sshd" in said
    assert server.setup("apply", port=5003)[0] == 10


def test_only_a_connection_after_the_reload_proves_anything(server: Server) -> None:
    # H4: bastaba con otro puerto, y una sesión de root abierta desde antes valía.
    assert server.setup("apply")[0] == 10
    reloaded = server.now
    for since in (reloaded - 1, reloaded - 900, reloaded):
        code, said = server.setup("confirm", port=4000, since=since)
        assert code == 11 and "got in before sshd read the change" in said, said
    # Si no se puede saber, no se confirma, y dice por qué.
    for extra in ({"HIDE": "1"}, {}):
        if not extra:
            server.write("var/lib/cayi-host/sshd-undo/reloaded", "102000\n")
        code, said = server.setup("confirm", port=5002, since=None, **extra)
        assert code == 11 and "cannot tell when this connection got in" in said
    assert server.undo.exists() and server.fire() == 0
    assert server.conf.read_text() == HARDENING


def test_after_a_restart_any_connection_is_new(server: Server) -> None:
    # Los segundos vuelven a empezar, y sshd ya arrancó con el cambio.
    assert server.setup("apply")[0] == 10
    server.write("proc/sys/kernel/random/boot_id", "boot-2\n")
    server.now = 20
    code, said = server.setup("confirm", port=5002)
    assert code == 0, said


@pytest.mark.parametrize("missing", ["proc/uptime", "proc/sys/kernel/random/boot_id"])
def test_without_knowing_when_sshd_reloaded_it_goes_back(server: Server, missing: str) -> None:
    # H1: no poder apuntarlo salía callado.
    (server.root / missing).unlink(missing_ok=True)
    (server.root / missing).mkdir()
    code, said = server.setup("apply")
    assert code == 1 and "when sshd reloaded cannot be written" in said, said
    assert server.conf.read_text() == HARDENING
    assert "AuthenticationMethods" not in server.read("sshd-running")


@pytest.mark.parametrize(
    ("fail", "active"),
    [
        (f"systemctl disable --now {TIMER}", TIMER),
        (f"systemctl is-active {TIMER}", TIMER),
        ("systemctl is-active cayi-sshd-undo.service", TIMER),
    ],
)
def test_an_undo_it_cannot_cancel_is_not_confirmed(server: Server, fail: str, active: str) -> None:
    assert server.setup("apply")[0] == 10
    code, said = server.setup("confirm", port=5002, FAKE_FAIL=fail)
    assert code == 11 and "cannot be cancelled" in said
    assert (server.root / "active" / active).exists()
    assert server.fire() == 0
    assert server.conf.read_text() == HARDENING


def test_sshd_that_no_longer_says_what_it_should_is_not_confirmed(server: Server) -> None:
    assert server.setup("apply")[0] == 10
    assert server.setup("confirm", port=5002, FAKE_FAIL="sshd -T")[0] == 11
    (server.conf.parent / "00-first.conf").write_text("X11Forwarding yes\n")
    code, said = server.setup("confirm", port=5003)
    assert code == 11 and "does not say what it should: X11Forwarding no" in said
    assert server.fire() == 0


def test_outside_ssh_there_is_nobody_to_confirm_so_sshd_is_not_touched(server: Server) -> None:
    code, said = server.setup("apply", SSH_CONNECTION="")
    assert code == 1 and "sshd: only from an ssh connection" in said
    assert server.conf.read_text() == HARDENING


def test_an_undo_that_is_already_running_wins(server: Server) -> None:
    assert server.setup("apply")[0] == 10
    server.write("active/cayi-sshd-undo.service", "activating\n")
    assert server.setup("confirm", port=5002)[0] == 11
    # O el archivo ya no es el que puso el script.
    server.write("active/cayi-sshd-undo.service", "")
    server.conf.write_text(HARDENING + ADDED + "# by hand\n")
    code, said = server.setup("confirm", port=5003)
    assert code == 11 and "is not the one this script wrote" in said
    assert server.fire() == 0
    assert server.conf.read_text() == HARDENING


@pytest.mark.parametrize(
    "after",
    [
        f"systemctl is-enabled {TIMER}",  # entre armarla y poner el archivo nuevo
        "sshd -T -C user=ops",
        "systemctl is-active cayi-sshd-undo.service",
        "systemctl reload ssh.service",  # sshd ya ha leído el cambio
    ],
)
def test_an_undo_in_the_middle_never_leaves_the_change(server: Server, after: str) -> None:
    # H1: el cambio se quedaba, sin vuelta atrás ni confirmación, y salía "as it should".
    code, said = server.setup("apply", "--reboot-at", "05:30", FAKE_UNDO_AFTER=after)
    assert code == 1 and "Going back to how it was" in said, said
    assert "sshd is back to how it was" in said
    assert "All of it is as it should" not in said and "Ready" not in said
    assert server.conf.read_text() == HARDENING
    running = server.root / "sshd-running"
    assert not running.exists() or "AuthenticationMethods" not in running.read_text()


@pytest.mark.parametrize(
    "meanwhile",
    [
        # Ha empezado, o ya no está puesta, justo cuando sshd lee el cambio.
        f"echo activating > {{root}}/active/{TIMER.replace('timer', 'service')}",
        f"rm {{root}}/active/{TIMER}",
        # Corre a la vez que se pone el archivo nuevo, y es ese el que se queda.
        "cp {conf} {root}/new; bash {undo}/undo.sh > /dev/null; cp {root}/new {conf};"
        " cp {conf} {root}/sshd-running",
    ],
)
def test_an_undo_at_the_same_time_as_the_reload_wins(server: Server, meanwhile: str) -> None:
    server.write("after-reload", meanwhile.format(
        root=server.root, conf=server.conf, undo=server.undo))  # fmt: skip
    code, said = server.setup("apply", "--reboot-at", "05:30")
    assert code == 1 and "the undo is not waiting any more" in said, said
    assert server.conf.read_text() == HARDENING
    assert "AuthenticationMethods" not in server.read("sshd-running")


def test_an_older_undo_waiting_to_try_again_is_stopped_first(server: Server) -> None:
    server.write("active/cayi-sshd-undo.service", "activating\n")
    assert server.setup("apply", "--reboot-at", "05:30")[0] == 10
    calls = server.calls()
    stopped = calls.index("systemctl stop cayi-sshd-undo.service")
    assert stopped < calls.index(f"systemctl enable {TIMER}")
    assert server.fire() == 0
    # Si no se deja parar, sshd no se toca.
    server.write("active/cayi-sshd-undo.service", "activating\n")
    code, said = server.setup("apply", port=5002, FAKE_FAIL="systemctl stop cayi-sshd-undo")
    assert code == 1 and "an earlier undo is still running. Not touched" in said
    assert server.conf.read_text() == HARDENING


@pytest.mark.parametrize(("times", "code"), [(1, 10), (15, 10), (1000, 1)])
def test_a_reload_takes_its_time(server: Server, times: int, code: int) -> None:
    # H2: systemd puede decir "reloading" un momento, y un reload bueno se daba por malo.
    server.write("slow", f"{times}\n")
    found, said = server.setup("apply")
    assert found == code, said
    assert (server.conf.read_text() == HARDENING) == (code == 1)


def test_ops_never_gets_the_lock_nor_hangs_it(server: Server) -> None:
    # H3: con el candado en la mano, ops podía impedir la confirmación.
    assert server.setup("apply", "--reboot-at", "05:30")[0] == 10
    assert not (server.root / "lock-leaked").exists()
    assert server.fire() == 0
    code, said = server.setup("apply", port=5002, FAKE_HANG="1")
    assert code == 1 and "cannot read" in said
    assert server.conf.read_text() == HARDENING


def test_ops_cannot_hold_the_script_by_keeping_the_output(server: Server) -> None:
    # R2: root esperaba a que un proceso de ops soltara la salida, sin fin y con el candado cogido.
    assert server.setup("apply", "--reboot-at", "05:30")[0] == 10
    try:
        code, said = server.setup("confirm", port=5002, FAKE_HANG="kept")
    finally:
        for pid in server.read("keepers").split():
            subprocess.run(["kill", pid], check=False, capture_output=True)
    assert code == 1, said
    # Lo que no se pudo leer se dice así, y no que alguien lo ha cambiado.
    assert "NOT CHECKED: cannot read the authorized_keys" in said and "see who did" not in said
    assert "ops: NOT CHECKED: cannot read its keys" in said


def test_a_copy_that_a_power_cut_emptied_is_not_put_back(server: Server) -> None:
    # R4: sin 00-hardening.conf mandaría 50-cloud-init.conf, que admite contraseñas.
    assert server.setup("apply")[0] == 10
    (server.conf.parent / ".00-hardening.conf.before").write_text("")
    assert server.fire() == 0
    assert server.conf.read_text() == HARDENING


def test_with_a_full_disk_the_undo_still_works(server: Server) -> None:
    # H8: copiaba antes de reponer, y sin sitio el cambio seguía puesto.
    assert server.setup("apply")[0] == 10
    copy = server.conf.parent / ".00-hardening.conf.before"
    assert copy.read_text() == HARDENING and copy.suffix != ".conf"
    assert server.fire(FAKE_FAIL="cp") == 0
    assert server.conf.read_text() == HARDENING and not copy.exists()
    # Si el reload falla con el archivo ya puesto, o alguien borra la copia, la otra vale.
    for again in ("reload", "deleted"):
        assert server.setup("apply", port=5002)[0] == 10
        if again == "reload":
            assert server.fire(FAKE_FAIL="systemctl reload-or-restart") == 1
        else:
            copy.unlink()
        assert server.fire() == 0
        assert server.conf.read_text() == HARDENING
    # Confirmado, no queda nada en la carpeta de sshd.
    assert server.setup("apply", port=5003)[0] == 10
    server.setup("confirm", port=5004)
    assert sorted(p.name for p in server.conf.parent.iterdir()) == [
        "00-hardening.conf", "50-cloud-init.conf"]  # fmt: skip


def test_if_it_cannot_go_back_now_it_is_scheduled_again(server: Server) -> None:
    code, said = server.setup("apply", FAKE_FAIL="systemctl reload")
    assert code == 1 and "it tries again by itself at" in said
    # La cuenta empieza otra vez: la primera podía haberse gastado ya.
    assert server.calls().count(f"systemctl restart {TIMER}") == 2
    assert server.fire() == 0
    assert server.conf.read_text() == HARDENING


@pytest.mark.parametrize("starts", [True, False])
def test_it_promises_to_go_back_only_if_something_will(server: Server, starts: bool) -> None:
    # R1: si no podía deshacer ni volver a programarlo, nadie lo repetía, y decía que volvería sola.
    # El temporizador ya saltó: systemd lo da por `active` igual.
    server.write("after-reload", f"touch {server.root}/etc-broken; echo 1 > {server.undo}/due; "
                 f"echo activating > {server.root}/active/cayi-sshd-undo.service")  # fmt: skip
    failing = {} if starts else {"FAKE_FAIL": "systemctl start --no-block"}
    code, said = server.setup("apply", port=5001, since=None, FAKE_BROKEN_ETC="1", **failing)
    assert code == 1, said  # nunca 10: nadie tiene que confirmar un cambio que se está deshaciendo
    assert "goes back by itself at" not in said.split("Going back to how it was")[1]
    assert (server.undo / "due").read_text() == "1\n"
    if starts:
        assert "tries again every 30 s. Do NOT close" in said
        assert "WAITING: a change of sshd that is being undone" in said
    else:
        assert "it could not go back. Do NOT close the sessions" in said
        assert "cannot tell that anything will undo it by itself" in said
    # Con /etc bien otra vez, la siguiente pasada lo deshace y empieza de nuevo.
    (server.root / "etc-broken").unlink()
    code, said = server.setup("apply", port=5002)
    assert code == 10 and "undo: sshd is back to how it was" in said, said


def test_the_undo_tries_again_until_sshd_is_back(server: Server) -> None:
    assert server.setup("apply")[0] == 10
    assert server.fire(FAKE_FAIL="systemctl reload-or-restart ssh.service") == 1
    assert server.undo.exists() and (server.root / "active" / TIMER).exists()
    service = (server.units / "cayi-sshd-undo.service").read_text()
    assert "\nRestart=on-failure\n" in service and "\nStartLimitIntervalSec=0\n" in service
    assert server.fire() == 0
    assert "AuthenticationMethods" not in server.read("sshd-running")


# --- sshd: cuándo no se toca --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fail", "why"),
    [
        ("sshd -t", "does not accept the files as they are now"),
        ("systemctl is-active ssh.service", "ssh.service is not active"),
        (f"systemctl enable {TIMER}", "cannot schedule the undo"),
        (f"systemctl is-active {TIMER}", "cannot schedule the undo"),
        (f"systemctl is-enabled {TIMER}", "cannot schedule the undo"),
        ("systemctl reload ssh.service", "sshd does not reload"),
    ],
)
def test_if_something_fails_sshd_stays_as_it_was(server: Server, fail: str, why: str) -> None:
    code, said = server.setup("apply", FAKE_FAIL=fail)
    assert code == 1 and why in said, said
    assert server.conf.read_text() == HARDENING
    assert "systemctl reload ssh.service" not in server.calls() or fail.endswith("ssh.service")
    assert server.fire() == -1
    assert "== Not finished" in said and "\nok: sshd" not in said


@pytest.mark.parametrize(
    ("other", "why"),
    [
        # Con las líneas de más el archivo no vale, o no manda: se ve antes de recargar.
        ("Match Address 10.0.0.0/8\n", "there is a Match in its files"),
        ("Include /etc/ssh/other.conf\n", "its files include others"),
        ("X11Forwarding yes\n", "already has a X11Forwarding"),
        ("PubkeyAuthentication no\n", "has 'pubkeyauthentication no' for root"),
        ("AuthorizedKeysFile /etc/ssh/keys/%u\n", "are read from '/etc/ssh/keys/%u'"),
        ("AuthenticationMethods password\n", "enters with 'password'"),
        ("AuthorizedKeysCommand /usr/bin/keys\n", "do not come from a file"),
        ("TrustedUserCAKeys /etc/ssh/ca.pub\n", "do not come from a file"),
        ("Broken\n", "sshd -T' does not say"),
    ],
)
def test_an_sshd_it_does_not_understand_is_not_touched(
    server: Server, other: str, why: str
) -> None:
    server.conf.write_text(HARDENING + other)
    server.sshd_reads()
    code, said = server.setup("apply")
    assert code == 1 and why in said, said
    assert server.conf.read_text() == HARDENING + other
    assert "systemctl reload ssh.service" not in server.calls()


def test_the_new_file_is_measured_before_sshd_reads_it(server: Server) -> None:
    # Otro archivo de antes que 00-hardening.conf manda: con las líneas puestas sigue sin valer.
    (server.conf.parent / "00-first.conf").write_text("X11Forwarding yes\n")
    server.sshd_reads()
    code, said = server.setup("apply")
    assert code == 1 and "still does not say what it should" in said, said
    assert server.conf.read_text() == HARDENING
    assert "systemctl reload ssh.service" not in server.calls()


def test_a_file_without_its_last_newline_is_not_glued(server: Server) -> None:
    server.conf.write_text(HARDENING.rstrip("\n"))
    server.sshd_reads()
    assert server.setup("apply")[0] == 10
    assert server.conf.read_text() == HARDENING + ADDED


def test_files_that_sshd_has_not_read_yet_are_somebody_elses(server: Server) -> None:
    server.write("ssh-read", "1790000000\n")
    code, said = server.setup("apply")
    assert code == 1 and "changed after sshd last read them" in said
    server.conf.write_text(HARDENING + ADDED)
    code, said = server.setup("check")
    assert "\nBY HAND: sshd: its files are right, but" in said and "\nok: sshd" not in said


@pytest.mark.parametrize(
    ("file", "more", "why"),
    [
        ("etc/ssh/sshd_config", "match address 10.0.0.0/8\n", "there is a Match in its files"),
        ("etc/ssh/sshd_config", "Include /etc/ssh/more/*.conf\n", "its files include others"),
        ("etc/default/ssh", 'SSHD_OPTS="-o X11Forwarding=yes"\n', "options of its own"),
    ],
)
def test_what_sshd_does_not_show_is_not_ok(server: Server, file: str, more: str, why: str) -> None:
    # H5: `sshd -T -C user=…` no enseña un Match por dirección ni las opciones con que arranca.
    done(server)
    server.write(file, server.read(file) + more)
    server.sshd_reads()
    code, said = server.setup("check", port=5003)
    assert code == 1 and "\nNOT CHECKED: sshd: " in said and why in said, said


def test_a_match_glued_to_the_file_before_is_seen(server: Server) -> None:
    # R3: el archivo anterior no acaba en salto de línea, y sshd los lee por separado.
    done(server)
    server.write("etc/ssh/sshd_config", server.read("etc/ssh/sshd_config") + "PrintMotd no")
    (server.conf.parent / "00-a.conf").write_text("Match Address 10.0.0.0/8\n")
    server.sshd_reads()
    code, said = server.setup("check", port=5003)
    assert code == 1 and "there is a Match in its files" in said, said


def test_a_reload_that_failed_is_not_ok(server: Server) -> None:
    # H6: systemd también mueve la fecha con un reload fallido.
    done(server)
    server.write("reload-result", "exit-code\n")
    code, said = server.setup("check", port=5003)
    assert code == 1 and "\nBY HAND: sshd: " in said and "its last reload failed" in said
    server.write("reload-result", "")
    code, said = server.setup("check", port=5004)
    assert code == 1 and "\nNOT CHECKED: sshd: " in said


def test_an_old_file_put_back_with_its_date_counts_as_changed(server: Server) -> None:
    # H6: un `cp -p` de un archivo viejo conserva su fecha.
    done(server)
    server.write("ssh-read", f"{int(server.conf.stat().st_ctime) - 100}\n")
    os.utime(server.conf, (1_790_000_000, 1_790_000_000))
    for path in (server.conf.parent / "50-cloud-init.conf", server.root / "etc/ssh/sshd_config"):
        os.utime(path, (1_790_000_000, 1_790_000_000))
    assert "\nBY HAND: sshd: " in server.setup("check", port=5003)[1]


@pytest.mark.parametrize(
    ("file", "line", "why"),
    [
        ("root/.ssh/authorized_keys", f"no-touch-required {KEYS['cayi-usb-key']}\n",
         "says no-touch-required: SHA256:1rYiSPZV2H9QsZrfrX/5nhreVmcpuSKQQYA/CKjnPfU cayi-usb-key"),
        ("home/ops/.ssh/authorized_keys",
         f'restrict,No-Touch-Required,command="x y" {KEYS["other-key"]}\n',
         "says no-touch-required: SHA256:baqJQcVDEweKmw1OiZxGooCG2MGxYtwsQQzzOstxmiA other-key"),
        ("root/.ssh/authorized_keys2", f"# old\n{KEYS['other-key']}\n",
         "sshd would stop reading: SHA256:baqJQcVDEweKmw1OiZxGooCG2MGxYtwsQQzzOstxmiA other-key"),
        ("home/ops/.ssh/authorized_keys2", "whatever\n", "a line that ssh-keygen cannot read"),
        # Un usuario que nadie esperaba también cuenta.
        ("none/.ssh/authorized_keys2", f"{KEYS['other-key']}\n", "which sshd would stop reading"),
    ],
)  # fmt: skip
def test_a_key_that_would_stop_working_stops_it(
    server: Server, file: str, line: str, why: str
) -> None:
    (server.root / file).parent.mkdir(parents=True, exist_ok=True)
    old = server.read(file) if (server.root / file).exists() else ""
    server.write(file, old + line)
    code, said = server.setup("apply")
    assert code == 1, said
    assert f"{server.root}/{file}" in said and why in said, said
    assert server.conf.read_text() == HARDENING
    assert "systemctl reload ssh.service" not in server.calls()
    # Lo demás sí se hace.
    assert "\nok: port 25" in said


@pytest.mark.parametrize("text", ["", "# nothing\n", "not a key\n"])
def test_without_a_key_to_enter_with_sshd_is_not_touched(server: Server, text: str) -> None:
    server.write("home/ops/.ssh/authorized_keys", text)
    code, said = server.setup("apply")
    assert code == 1 and "no key that ssh-keygen can read in" in said
    assert server.conf.read_text() == HARDENING


def test_an_empty_authorized_keys2_is_fine_and_ops_files_are_read_as_ops(server: Server) -> None:
    server.write("home/ops/.ssh/authorized_keys2", "# nothing\n\n")
    assert server.setup("apply")[0] == 10
    read = [c for c in server.calls() if "home/ops" in c]
    assert read and all(c.startswith("runuser -u ops -- head ") for c in read)


def test_it_says_which_key_is_proved_and_never_that_all_are(server: Server) -> None:
    server.write("journal", "Accepted publickey for root from 192.0.2.1 port 5002 ssh2: ED25519-SK "
                 "SHA256:1rYiSPZV2H9QsZrfrX/5nhreVmcpuSKQQYA/CKjnPfU\n"
                 "Accepted publickey for root from 192.0.2.1 port 5009 ssh2: ED25519 "
                 "SHA256:baqJQcVDEweKmw1OiZxGooCG2MGxYtwsQQzzOstxmiA\n")  # fmt: skip
    assert server.setup("apply")[0] == 10
    code, said = server.setup("confirm", port=5002)
    assert "(ED25519-SK)\n" in said.split("and this connection got in with SHA256:1rYiSPZV2H9Q")[1]
    assert re.findall(r"  (\w+): (proved|not tried)\b.* (\S+) \(", said) == [
        ("root", "proved", "cayi-usb-key"), ("root", "not tried", "other-key"),
        ("ops", "not tried", "cayi-usb-key"), ("ops", "not tried", "other-key")]  # fmt: skip


def test_ready_only_next_to_the_key_that_got_in(server: Server) -> None:
    # H4: "is ready" salía aunque no se supiera qué llave había entrado. Y lo que otro escriba en
    # el journal con esas palabras, pero no al principio, no cuenta.
    done(server)
    server.write("journal", "Invalid user Accepted publickey for root from 192.0.2.1 port 5003 "
                 "ssh2: ED25519 SHA256:baqJQcVDEweKmw1OiZxGooCG2MGxYtwsQQzzOstxmiA\n")  # fmt: skip
    code, said = server.setup("check", port=5003)
    assert code == 0 and "Ready" not in said
    assert "the journal does not say which key opened this connection" in said


def test_keys_changed_by_somebody_in_between_are_said(server: Server) -> None:
    assert server.setup("apply", "--reboot-at", "05:30")[0] == 10
    server.write("home/ops/.ssh/authorized_keys", KEYS["other-key"] + "\n")
    code, said = server.setup("confirm", port=5002)
    assert code == 1 and "WARNING: an authorized_keys of root ops is not the one" in said


# --- Paquetes, zram, reinicio y el 25 -------------------------------------------------------------


def test_apt_asks_nothing_keeps_config_files_and_waits(server: Server) -> None:
    server.write("apt-busy", "2\n")
    code, said = server.setup("apply")
    assert code == 10, said
    assert "waiting for another apt" in said and server.calls().count("sleep 15") == 2
    assert not (server.root / "asked").exists()
    real = [c for c in server.calls() if c.startswith("apt-get ") and " -s " not in c]
    assert len(real) == 5
    for call in real:
        assert "-y -o DPkg::Lock::Timeout=900" in call
        assert "--force-confdef" in call and "--force-confold" in call
    assert any("--no-remove python3-venv systemd-zram-generator" in c for c in real)
    assert "DEBIAN_FRONTEND=noninteractive" in (ROOT / "server/host/setup.sh").read_text()


@pytest.mark.parametrize("step", ["update", "install"])
def test_a_failed_apt_is_said_and_the_rest_goes_on(server: Server, step: str) -> None:
    options = "-y -o DPkg::Lock::Timeout=900 -o Dpkg::Options::=--force-confdef"
    options += " -o Dpkg::Options::=--force-confold"
    code, said = server.setup("apply", FAKE_FAIL=f"apt-get {options} {step}")
    assert "FAILED: apt-get " + step in said and "apt-get: no" in said
    assert "FAILED: zram: systemd-zram-generator is not installed" in said
    assert "\nTODO: packages" in said.split("== 3.")[1]
    assert code == 10  # lo de sshd sí, y sigue pendiente de confirmar
    code, said = server.setup("confirm", port=5002)
    assert code == 1 and "\nTODO: packages" in said


def test_zram_never_overwrites_and_measures_the_swap(server: Server) -> None:
    conf = server.root / "etc/systemd/zram-generator.conf"
    conf.write_text("[zram0]\n")
    code, said = server.setup("apply")
    assert "\nBY HAND: zram" in said and conf.read_text() == "[zram0]\n"
    conf.unlink()
    assert server.fire() == 0
    assert "ok: zram" in server.setup("apply", port=5002)[1]
    server.write("proc/swaps", "Filename Type\n/dev/zram0 partition 2007036 0 100\n")
    code, said = server.setup("check", port=5003)
    assert "\nBY HAND: zram: the swap is 1959 MiB and should be 976" in said


def test_the_journal_is_kept_for_a_year_and_nothing_else_wins_over_it(server: Server) -> None:
    conf = server.root / "etc/systemd/journald.conf.d/90-cayi.conf"
    # Lo que podría traer una imagen.
    server.write("etc/systemd/journald.conf", "[Journal]\nSystemMaxUse=1G\nMaxRetentionSec=7day\n")
    said = server.setup("check")[1]
    assert "\nTODO: journal" in said and "MaxRetentionSec=7day" in said and not conf.exists()
    said = server.setup("apply")[1]
    assert "\nok: journal: kept for a year" in said.split("== 3.")[1], said
    assert "MaxRetentionSec=1year" in conf.read_text() and conf.stat().st_mode & 0o777 == 0o644
    assert server.calls().count("systemctl restart systemd-journald.service") == 1
    # Otro archivo que manda más, o el nuestro cambiado: se dice, y no se pisa.
    other = conf.with_name("95-image.conf")
    other.write_text("[Journal]\nMaxRetentionSec=7day\n")
    said = server.setup("check", port=5002)[1]
    assert "\nBY HAND: journal: another file" in said and "MaxRetentionSec=7day" in said
    # También con espacios alrededor del igual, que systemd admite.
    other.write_text("[Journal]\nMaxRetentionSec = 7day\n")
    assert "\nBY HAND: journal: another file" in server.setup("check", port=5004)[1]
    other.unlink()
    conf.write_text("[Journal]\n")
    said = server.setup("check", port=5003)[1]
    assert "\nBY HAND: journal" in said and conf.read_text() == "[Journal]\n"


def test_a_file_that_journald_has_not_read_is_not_ok(server: Server) -> None:
    # Cortado entre escribirlo y reiniciar.
    conf = server.root / "etc/systemd/journald.conf.d/90-cayi.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text((ROOT / "server/host/journald-cayi.conf").read_text())
    assert "\nTODO: journal: restart journald" in server.setup("check")[1]
    said = server.setup("apply")[1]
    assert "\nok: journal" in said.split("== 3.")[1], said


def test_without_a_journald_that_runs_sshd_is_not_touched(server: Server) -> None:
    (server.root / "journald-dead").touch()
    sshd = server.conf.read_text()
    code, said = server.setup("apply", FAKE_FAIL="systemctl restart systemd-journald.service")
    assert code == 1 and "sshd is not touched in this run" in said
    assert server.conf.read_text() == sshd
    assert not any("reload ssh.service" in call for call in server.calls())


def test_a_journald_that_does_not_start_goes_back(server: Server) -> None:
    said = server.setup("apply", FAKE_FAIL="systemctl restart systemd-journald.service")[1]
    assert "FAILED: journal: journald does not start with it" in said
    assert not (server.root / "etc/systemd/journald.conf.d/90-cayi.conf").exists()


def test_the_hour_of_the_reboot_is_cayis(server: Server) -> None:
    assert server.setup("apply")[0] == 10
    code, said = server.setup("confirm", port=5002)
    # Sin hora no se toca, se dice, y no cuenta como pendiente.
    assert code == 0 and "MISSING, BUT NOT AN ERROR: no hour" in said
    assert not (server.units / "cayi-host-reboot.timer").exists()
    assert server.setup("apply", "--reboot-at", "05:30", port=5003)[0] == 0
    code, said = server.setup("apply", "--reboot-at", "14:05", port=5004)
    assert code == 0 and "ok: reboot: at 14:05 in Madrid" in said
    timer = (server.units / "cayi-host-reboot.timer").read_text()
    assert re.findall(r"(?m)^OnCalendar=.*", timer) == ["OnCalendar=*-*-* 14:05:00 Europe/Madrid"]
    assert "systemctl restart cayi-host-reboot.timer" in server.calls()
    said = server.setup("check", port=5005)[1]
    assert "ok: reboot: at 14:05" in said and "one is waiting now" not in said
    server.write("run/reboot-required", "")
    assert "one is waiting now, so it will reboot" in server.setup("check", port=5006)[1]
    service = (server.units / "cayi-host-reboot.service").read_text()
    assert f"\nConditionPathExists={server.root}/run/reboot-required\n" in service


@pytest.mark.parametrize("value", ["true", "1", "yes"])
def test_two_automatic_reboots_are_refused(server: Server, value: str) -> None:
    server.write("etc/apt/apt.conf.d/52", f'Unattended-Upgrade::Automatic-Reboot "{value}";\n')
    code, said = server.setup("apply", "--reboot-at", "05:30")
    assert "\nBY HAND: reboot: unattended-upgrades already reboots by itself" in said
    assert not (server.units / "cayi-host-reboot.timer").exists()


@pytest.mark.parametrize("hour", ["24:00", "5:30", "05:60", "05:30; x", ""])
def test_a_wrong_hour_changes_nothing(server: Server, hour: str) -> None:
    before = server.files()
    assert server.setup("apply", "--reboot-at", hour)[0] == 2
    assert server.files() == before


@pytest.mark.parametrize(
    ("change", "said_why"),
    [
        ("listen", "it belongs to postfix, not to exim4"),
        ("plan-more", "it would also take cron, which was not installed because of exim4"),
        ("plan-used", "it would also take bsd-mailx, which mdadm uses"),
        ("plan-install", "apt would install something else: postfix"),
        ("plan-empty", "apt does not say what removing it would take"),
    ],
)
def test_what_listens_on_25_stays_if_more_would_go(
    server: Server, change: str, said_why: str
) -> None:
    purge = "Purg exim4-base [4.98]\nPurg exim4-daemon-light [4.98]\n"
    server.write("dpkg", server.read("dpkg") + "cron manual\n")
    server.write("rdepends-bsd-mailx", "bsd-mailx\nReverse Depends:\n |exim4-base\n  mdadm\n")
    if change == "listen":
        server.listen("/usr/sbin/master")
    else:
        more = {"plan-more": "Remv cron [3]\n", "plan-used": "Remv bsd-mailx [8]\n",
                "plan-install": "Inst postfix (3.10 Debian:13 [amd64])\n"}  # fmt: skip
        server.write("plan", "" if change == "plan-empty" else more[change] + purge)
    before = server.read("dpkg")
    code, said = server.setup("apply")
    assert (
        f"\nBY HAND: port 25: {'' if change == 'listen' else 'it is exim4, but it stays: '}" in said
    )
    assert said_why in said
    assert server.read("dpkg").startswith(before)
    assert not any("purge" in c and " -s " not in f" {c} " for c in server.calls())
    assert server.setup("confirm", port=5002)[0] == 1


def test_exim_stopped_would_come_back_at_the_next_boot(server: Server) -> None:
    # H7: parado salía "ok".
    server.write("listen25", "")
    code, said = server.setup("check")
    assert "\nTODO: port 25: nothing listens now, but exim4 is installed" in said
    server.write("plan", "Purg exim4-base [4]\nRemv cron [3]\n")
    assert "\nBY HAND: port 25: nothing listens now, but" in server.setup("check", port=5002)[1]
    (server.root / "plan").unlink()
    assert "\nok: port 25" in server.setup("apply", port=5003)[1]
    code, said = server.setup("check", port=5004, FAKE_FAIL="dpkg-query -W -f ${db:Status-Abbrev}")
    assert "\nNOT CHECKED: port 25: nothing listens" in said


def test_what_only_exim_needs_goes_with_it(server: Server) -> None:
    server.write("rdepends-bsd-mailx", "bsd-mailx\nReverse Depends:\n |exim4-base\n")
    server.write("plan", "Remv bsd-mailx [8]\nPurg exim4-base [4]\nPurg exim4-daemon-light [4]\n")
    code, said = server.setup("apply")
    assert "-- removed bsd-mailx exim4-base exim4-daemon-light" in said
    assert "\nok: port 25: nothing listens" in said


@pytest.mark.parametrize(
    ("fail", "item", "says"),
    [
        ("dpkg-query -W -f ${db:Status-Status}", "packages", "NOT CHECKED"),
        ("dpkg-query -W -f ${db:Status-Abbrev}", "port 25", "NOT CHECKED"),
        ("python3", "packages", "NOT CHECKED"),
        ("apt-config", "reboot", "NOT CHECKED"),
        ("systemd-analyze calendar", "reboot", "NOT CHECKED"),
        ("systemd-analyze cat-config", "journal", "NOT CHECKED"),
        ("systemctl show -p ActiveEnterTimestamp", "journal", "NOT CHECKED"),
        ("systemctl show -p NextElapse", "reboot", "NOT CHECKED"),
        ("systemctl is-active cayi-host-reboot.timer", "reboot", "TODO"),
        ("systemctl is-enabled cayi-host-reboot.timer", "reboot", "TODO"),
        ("ss -H", "port 25", "NOT CHECKED"),
        ("dpkg-query -S", "port 25", "NOT CHECKED"),
        ("sshd -T", "sshd", "NOT CHECKED"),
        ("sshd -T -C user=ops", "sshd", "NOT CHECKED"),
        ("systemctl show -p StateChangeTimestamp", "sshd", "NOT CHECKED"),
        ("systemctl show -p ReloadResult", "sshd", "NOT CHECKED"),
    ],
)
def test_nothing_is_ok_without_an_answer(server: Server, fail: str, item: str, says: str) -> None:
    done(server)
    if fail == "dpkg-query -S":
        server.listen("/usr/sbin/exim4")
    code, said = server.setup("check", port=5003, FAKE_FAIL=fail)
    assert code == 1, said
    assert f"\nok: {item}" not in said
    assert f"\n{says}: {item}" in said, said
    assert said.count("\nok: ") == 5


@pytest.mark.parametrize("missing", ["proc/swaps", "proc/meminfo"])
def test_a_swap_it_cannot_read_is_not_ok(server: Server, missing: str) -> None:
    done(server)
    (server.root / missing).unlink()
    code, said = server.setup("check", port=5003)
    assert code == 1 and "\nNOT CHECKED: zram" in said


# --- A quién se niega -----------------------------------------------------------------------------


def test_it_refuses_before_changing_anything(server: Server) -> None:
    before = [c for c, _ in server.files().values()]
    for extra, why in (({"FAKE_EUID": "1000"}, "run it as root"),
                       ({"FAKE_OWNER": "12345"}, "is not root's"),
                       ({"FAKE_OWNER": "no-such-user"}, "cannot tell who owns")):  # fmt: skip
        code, said = server.setup("apply", port=5001, since=None, **extra)
        assert code == 2 and why in said, said
    server.write("etc/os-release", 'ID=ubuntu\nVERSION_ID="13"\n')
    assert server.setup("apply")[0] == 2
    server.write("etc/os-release", 'ID=debian\nVERSION_ID="13"\n')
    (server.code / "sshd-undo.sh").unlink()
    assert "sshd-undo.sh is missing" in server.setup("apply")[1]
    assert [c for c, _ in server.files().values()] == before


def test_two_at_once_do_not_mix(server: Server) -> None:
    store = server.root / "var/lib/cayi-host"
    store.mkdir()
    hold = ["flock", str(store / "lock"), "sh", "-c", "echo in; read x"]
    with subprocess.Popen(hold, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as other:
        assert other.stdout is not None
        other.stdout.readline()
        code, said = server.setup("apply")
        other.communicate("\n")
    assert code == 2 and "another setup.sh is still working" in said
