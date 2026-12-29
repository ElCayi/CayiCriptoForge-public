"""Los scripts de root de las alarmas, ejecutados enteros en un servidor de juguete.

En tests/alarms_host.py. Dos cosas: que root solo crea en carpetas suyas y nunca lee, escribe ni
sigue un enlace dentro de las de un servicio, tampoco si alguien planta uno; y que la comprobación
de las jaulas (jails.sh) distingue lo que falla de lo que no pudo mirar y de lo que está caído
fuera. Las jaulas de verdad solo se prueban en el servidor.
"""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from alarms_host import COMMIT, LIVE, ROOT, SERVICE_DIRS, Host
from cayiforge.alarms import layout

SECRET = "TOP-SECRET-1234"


@pytest.fixture
def host(tmp_path: Path) -> Host:
    """Un servidor recién puesto a punto, sin las alarmas."""
    return Host(tmp_path)


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """Una carpeta de root, fuera de la de estado, con un secreto dentro."""
    folder = tmp_path / "root-only"
    folder.mkdir()
    (folder / "secret").write_text(SECRET + "\n")
    return folder


def untouched(host: Host, outside: Path) -> None:
    """Comprueba que `outside` sigue igual y que ningún cambio de dueño salió de la de estado."""
    assert [p.name for p in outside.iterdir()] == ["secret"]
    assert (outside / "secret").read_text() == SECRET + "\n"
    state = host.state.resolve()
    for path in host.chowned():
        # Con -h se cambia la entrada, no a dónde lleva: cuenta la carpeta donde está.
        where = path.parent.resolve() / path.name
        assert where.is_relative_to(state) or where.is_relative_to(host.root / "etc"), path


def test_a_first_install_leaves_each_folder_to_its_owner(host: Host) -> None:
    code, said = host.install()
    assert code == 0, said
    assert f"installed {COMMIT}" in said
    assert host.owner(host.state) == f"root:{LIVE}"
    assert host.owner(host.state / "outbox") == f"root:{LIVE}"
    assert {d: host.owner(host.state / d) for d in SERVICE_DIRS} == SERVICE_DIRS
    modes = {
        d: oct((host.state / d).stat().st_mode & 0o777) for d in (".", "outbox", *SERVICE_DIRS)
    }
    assert modes.pop("state") == "0o700" and set(modes.values()) == {"0o750"}
    assert host.inside() == []


def test_install_refuses_what_is_not_roots(host: Host) -> None:
    # H1: si lo extraído es de ops, ops puede cambiar lo que root va a ejecutar. Aquí todo es de
    # quien corre los tests, que hace de root: se le pide que sea de otro.
    script = host.sent / "server/cayi-alarms/install.sh"
    text = script.read_text()
    assert text.count('find "$src" ! -user ') == 1
    script.write_text(re.sub(r'(find "\$src" ! -user) \S+', r"\1 65533", text))
    code, said = host.install()
    assert code == 1 and "is not root's" in said and "Nothing changed" in said
    assert not host.state.exists() and not host.base.exists()


def test_the_scripts_and_the_python_agree_on_the_folders() -> None:
    # layout.py es el único sitio del Python; los scripts y las unidades llevan las suyas escritas.
    state = Path("/var/lib/cayi-alarms")
    dirs = {str(d(state).relative_to(state)) for d in (layout.live, layout.seen, layout.outbox)}
    assert dirs == set(SERVICE_DIRS) - {"state"}
    server = ROOT / "server/cayi-alarms"
    fetch, record = (server / "fetch.sh").read_text(), (server / "record-cycle.sh").read_text()
    admin = (server / "admin.sh").read_text()
    assert f"want=$state/{layout.want(state).relative_to(state)}/$pair" in fetch
    assert "$state/live/last-cycle" in fetch and "}/live\n" in record
    assert f'"$state/{layout.once(state).relative_to(state)}"' in admin
    tmp, outbox = (p(state).relative_to(state) for p in (layout.tmp, layout.outbox))
    assert f'ln "{tmp}/$2.json" "{outbox}/$2.json"' in admin
    # El vivo enlaza de tmp/ a la bandeja: un solo montaje de escritura para los dos, y ninguno
    # más por debajo (entre dos, link() da EXDEV).
    for unit in ("cayi-alarms.service", "cayi-alarms-prune.service"):
        text = (server / unit).read_text()
        [writable] = re.findall(r"^ReadWritePaths=(.*)$", text, re.M)
        assert writable == str(state)
        others = re.findall(r"^(?:ReadOnly|Inaccessible)Paths=(.*)$", text, re.M)
        assert sorted(others) == ["-/run/dbus -/run/systemd/resolve",
                                  str(state / "seen"), str(state / "state")]  # fmt: skip


@pytest.mark.parametrize("folder", ["", "outbox", *SERVICE_DIRS])
def test_install_does_not_follow_a_folder_that_is_a_link(
    host: Host, outside: Path, folder: str
) -> None:
    planted = host.state / folder
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.symlink_to(outside)
    code, said = host.install()
    assert code != 0 and "is not a folder" in said
    assert planted.is_symlink()
    untouched(host, outside)
    assert host.inside() == []


def test_install_refuses_a_root_folder_that_belongs_to_a_service(host: Host) -> None:
    host.state.mkdir()
    (host.root / "owners").write_text(f"{host.state}\t{LIVE}:{LIVE}\n")
    code, said = host.install()
    assert code != 0 and f"belongs to {LIVE}:{LIVE}, not to root" in said


def test_install_reads_last_cycle_as_the_live(host: Host, outside: Path) -> None:
    # Un last-cycle que es un enlace al secreto: lo abre el usuario del vivo (que en el servidor no
    # podría leerlo), su contenido no sale y no vale como un ciclo bueno.
    code, said = host.install(FAKE_CYCLE="symlink", FAKE_SECRET=str(outside / "secret"))
    assert code == 1 and "the test cycle failed (not-run" in said
    assert "first install undone" in said
    assert SECRET not in said
    assert any(c.startswith(f"runuser {LIVE}: ") and "live/last-cycle" in c for c in host.calls())
    assert host.inside() == []
    untouched(host, outside)


def plant(host: Host, outside: Path) -> None:
    """Pone enlaces donde podría un vivo comprometido: `last-cycle` y carpetas de dentro."""
    live = host.state / "live"
    (live / "last-cycle").unlink(missing_ok=True)
    (live / "last-cycle").symlink_to(outside / "secret")
    for name in ("cursor", "once", "tmp"):
        (live / name).symlink_to(outside)
    (host.state / "outbox/alarms/a1.json").symlink_to(outside / "secret")


def test_status_and_rearm_never_open_anything_of_a_service_as_root(
    host: Host, outside: Path
) -> None:
    assert host.install()[0] == 0
    plant(host, outside)
    code, said = host.admin("status")
    assert code == 3, said  # el token no está: falta mirar quién lo lee
    assert "its line in live/last-cycle is not one of record-cycle.sh" in said
    assert SECRET not in said
    code, said = host.admin("rearm", "btc-46500")
    assert code != 0 and "no once mark" in said
    assert host.inside() == []
    untouched(host, outside)


@pytest.mark.parametrize("field", [0, 4, 5, 6])
def test_what_the_live_wrote_is_never_evaluated(host: Host, field: int) -> None:
    # `$((…))` evalúa lo que haya en la variable, también `a[$(orden)]`: con una línea así en
    # last-cycle, `status` ejecutaba como root lo que quisiera el vivo.
    assert host.install()[0] == 0
    pwned = host.root / "pwned"
    words: list[str] = ["1765000000", "success", "exited", "0", "104857600", "0", "1765000000"]
    words[field] = f"a[$(touch${{IFS}}{pwned})]"
    (host.state / "live/last-cycle").write_text(" ".join(words) + "\n")
    code, said = host.admin("status")
    assert code == 3, said
    assert "is not one of record-cycle.sh" in said
    assert not pwned.exists()


def test_uninstall_does_not_follow_what_a_service_planted(host: Host, outside: Path) -> None:
    assert host.install()[0] == 0
    plant(host, outside)
    code, said = host.uninstall()
    assert code == 0, said
    assert {host.owner(host.state / d) for d in SERVICE_DIRS} == {"root:root"}
    assert host.owner(host.state / "live/cursor") == "root:root"  # el enlace, no a dónde lleva
    assert host.inside() == []
    untouched(host, outside)
    # Al volver, cada carpeta a su dueño, y las de root siguen siendo suyas.
    code, said = host.install()
    assert code == 0, said
    assert {d: host.owner(host.state / d) for d in SERVICE_DIRS} == SERVICE_DIRS
    assert host.owner(host.state) == host.owner(host.state / "outbox") == f"root:{LIVE}"
    untouched(host, outside)
    code, said = host.uninstall("--purge")
    assert code == 0, said
    assert not host.state.exists()
    assert (outside / "secret").exists()


def test_a_reinstall_gives_each_folder_back_the_last(host: Host) -> None:
    # M5: con la carpeta antes que lo de dentro, un corte a medias la dejaba del servicio, la
    # siguiente instalación se la saltaba y lo de dentro seguía siendo de root.
    assert host.install()[0] == 0
    (host.state / "live/cursor").mkdir()
    (host.state / "live/cursor/x").write_text("1")
    assert host.uninstall()[0] == 0
    before = len(host.chowned())
    assert host.install()[0] == 0
    given = [p for p in host.chowned()[before:] if p.is_relative_to(host.state / "live")]
    names = [str(p.relative_to(host.state)) for p in given]
    assert names.index("live/cursor/x") < names.index("live/cursor") < names.index("live")
    assert names[-1] == "live"


def test_root_never_runs_the_dispatcher(host: Host) -> None:
    # M4: el binario, con todos sus crates, corría como root para ver si arranca.
    binary = host.sent / "build/cayi-notify"
    binary.write_text(binary.read_text().replace("exit 0", "[[ ${AS_USER:-} == cayi-notify ]]"))
    sha = hashlib.sha256(binary.read_bytes()).hexdigest()
    (host.sent / "build/cayi-notify.sha256").write_text(f"{sha}  cayi-notify\n")
    code, said = host.install()
    assert code == 0, said


def test_status_does_not_wait_on_an_envelope_that_is_a_pipe(host: Host) -> None:
    # M3: el vivo cambia un sobre ya enviado por una tubería, y `status --root` no volvía.
    assert host.install()[0] == 0
    (host.state / "state/alarms").mkdir()
    for name, text in (("a1", None), ("a2", '{"urgent":true}')):
        (host.state / f"state/alarms/{name}.sent").write_text("")
        if text is None:
            os.mkfifo(host.state / f"outbox/alarms/{name}.json")
        else:
            (host.state / f"outbox/alarms/{name}.json").write_text(text)
    code, said = host.admin("status")
    assert code == 3 and "ringing a2" in said and "ringing a1" not in said
    assert "2 envelopes, 1 ringing" in said


def test_a_rollback_leaves_no_probe_and_asks_to_keep_the_output(host: Host) -> None:
    # I-10: si se corta en plena sonda, quedaba su copia en /run.
    probe = host.root / "run/systemd/system/cayi-probe-1-2.service"
    script(host, f"touch {probe}; mkdir {host.root}/run/cayi-jail.x; false\n")
    code, said = host.install()
    assert code == 1 and "save all of this output" in said
    assert not probe.exists() and not list((host.root / "run").glob("cayi-jail.*"))


def test_a_hard_link_stops_the_uninstall_and_the_install(host: Host, outside: Path) -> None:
    assert host.install()[0] == 0
    (host.state / "live/x").hardlink_to(outside / "secret")
    code, said = host.uninstall()
    assert code == 1 and "more than one hard link" in said and "nothing removed" in said
    assert (host.base / "current").exists()
    code, said = host.install()
    assert code != 0 and "more than one hard link" in said


# --- La vuelta atrás ------------------------------------------------------------------------

NEXT = "d1" * 20  # el commit de una actualización


@pytest.mark.parametrize(
    "broken",
    [
        # Falla una orden dentro de `$( … )`: antes la vuelta atrás corría ahí y otra vez fuera, ya
        # sin la copia, y borraba las unidades de la versión anterior.
        {"FAKE_FAIL": "show -p MemoryHigh"},
        {"FAKE_FAIL": "show -p MemoryMax"},
        {"FAKE_FAIL": "show -p ActiveState"},
        # Un drop-in que quita el techo: antes, un error de `set -u` sin vuelta atrás.
        {"FAKE_HIGH": "infinity"},
        {"FAKE_CYCLE": "blind"},
    ],
    ids=lambda b: "-".join(b.values()).replace(" ", "-"),
)
def test_a_failed_update_goes_back_once_to_what_was_there(
    host: Host, broken: dict[str, str]
) -> None:
    code, said = host.install()
    assert code == 0, said
    before = host.installed()
    assert len(before) == 10 and f"commit {COMMIT}" in before["checked"]
    assert "cayi-alarms.timer" in before["enabled"]
    host.change()
    code, said = host.install(NEXT, **broken)
    assert code == 1, said
    assert said.count("rolling back") == 1, said
    assert f"back on {COMMIT}" in said
    assert host.installed() == before
    code, said = host.install(NEXT)
    assert code == 0 and host.installed() != before, said


def script(host: Host, after_the_switch: str = "") -> Path:
    """El install.sh de `sent`; con `after_the_switch`, lo que haría además tras conmutar."""
    path = host.sent / "server/cayi-alarms/install.sh"
    text = path.read_text()
    line = 'mv -T "$configs/.current-new" "$configs/current"\n'
    assert text.count(line) == 1
    path.write_text(text.replace(line, line + after_the_switch))
    return path


def test_an_error_that_kills_bash_goes_back_too(host: Host) -> None:
    # Una variable sin poner sale sin disparar ERR: la vuelta atrás la hace la trampa de EXIT.
    assert host.install()[0] == 0
    before = host.installed()
    host.change()
    script(host, "echo $not_set\n")
    code, said = host.install(NEXT)
    assert code == 1 and "not_set" in said and said.count("rolling back") == 1
    assert host.installed() == before


def test_a_rollback_without_its_copy_never_deletes_the_units(host: Host) -> None:
    # La defensa de más: si la copia de las unidades no está, se quedan las que hay, y no dice que
    # todo volvió.
    assert host.install()[0] == 0
    host.change()
    script(host, 'rm -rf "$backup"\nfalse\n')
    code, said = host.install(NEXT)
    assert code == 1 and f"NOT fully back on {COMMIT}" in said and "cayi-notify.service" in said
    assert sum(name.startswith("cayi-") for name in host.installed()) == 6


def test_a_cut_connection_never_leaves_configs_nobody_tested(host: Host) -> None:
    # M1: la primera línea que escribe `configs` va después de conmutar; con la conexión cortada,
    # SIGPIPE mataba bash y se quedaban los configs nuevos, sin su ciclo de prueba.
    assert host.install()[0] == 0
    before = host.installed()
    code, _ = host.admin("configs", NEXT, str(host.sent), CUT="1")
    assert code == 1
    assert host.installed() == before
    assert host.calls()[-1] == "systemctl start cayi-alarms.timer"
    code, said = host.admin("configs", NEXT, str(host.sent), FAKE_CYCLE="blind")
    assert code == 1 and f"back on the configs of {COMMIT}" in said
    assert host.installed() == before
    code, said = host.admin("configs", NEXT, str(host.sent))
    assert code == 0, said
    assert host.installed()[str(host.base / "configs/current")] == NEXT


def test_a_cut_connection_leaves_the_timers_of_an_uninstall_that_refuses(
    host: Host, outside: Path
) -> None:
    assert host.install()[0] == 0
    before = host.installed()
    (host.state / "live/x").hardlink_to(outside / "secret")
    code, _ = host.uninstall(CUT="1")
    assert code == 1
    assert host.installed() == before


# --- Las jaulas ----------------------------------------------------------------------------

SERVER = ROOT / "server" / "cayi-alarms"
UNITS = ("cayi-alarms-fetch", "cayi-notify", "cayi-alarms", "cayi-alarms-prune")
OURS = "the jails are not as they should"
OUTSIDE = "something outside is down; install again later"


def lines(said: str, *starts: str) -> list[str]:
    """Las líneas de `said` que empiezan por alguno de `starts`."""
    return [line for line in said.splitlines() if line.startswith(starts)]


def test_the_jails_are_checked_before_enabling_anything(host: Host) -> None:
    code, said = host.install()
    assert code == 0, said
    assert "ok: the jails, checked from inside, each refusal with its control" in said
    assert not lines(said, "FAIL", "NOT CHECKED:")
    for unit, hosts in (
        ("cayi-alarms-fetch", ("api.hyperliquid.xyz", "hc-ping.com")),
        ("cayi-notify", ("api.telegram.org", "hc-ping.com")),
    ):
        assert f"ok: {unit}.service does not reach 127.0.0.1 10.255.255.254" in said
        assert all(f"ok: {unit}.service reaches {h}" in said for h in hosts)
    for unit in ("cayi-alarms", "cayi-alarms-prune"):
        for layer in ("its network jail", "PrivateNetwork= alone"):
            assert f"ok: {unit}.service does not reach 192.0.2.1: {layer}" in said
        for path in ("dbus/system_bus_socket", "systemd/resolve/io.systemd.Resolve"):
            assert len([x for x in lines(said, f"ok: {unit}.service does not") if path in x]) == 2
        assert f"ok: {unit}.service does not reach system call 425" in said
        assert f"ok: {unit}.service links from live/tmp/ to outbox/alarms/" in said
    # El token aún no está: no se da por comprobado.
    [later] = lines(said, "NOT CHECKED YET")
    assert "/etc/cayi-notify/telegram-token" in later
    calls = host.calls()
    first_probe = next(i for i, c in enumerate(calls) if c.startswith("systemctl start cayi-probe"))
    assert first_probe < calls.index("systemctl enable --now cayi-alarms.timer"
                                     " cayi-alarms-prune.timer")  # fmt: skip
    assert not list((host.root / "run/systemd/system").iterdir())  # no queda ninguna copia
    assert not list((host.root / "run").glob("cayi-jail.*"))
    assert len(lines(said, "ok: cayi")) > 20 and said.count("no capabilities and a system") == 4
    assert "Not looked at: the rest of each unit" in said


@pytest.mark.parametrize(
    ("fails", "found"),
    [
        # I-2: un systemd-analyze que no conoce la opción se nota antes de conmutar.
        ("systemd-analyze", "does not know --recursive-errors= (above). Nothing switched"),
        # M2: si runuser no funciona, "no lo lee" no es una respuesta.
        ("runuser", "NOT CHECKED: who reads "),
    ],
)
def test_what_could_not_be_checked_is_not_an_ok(host: Host, fails: str, found: str) -> None:
    code, said = host.install(FAKE_FAIL=fails)
    assert code == 1 and found in said, said
    assert "ok: units verify" not in said or fails != "systemd-analyze"
    assert "ok: no service user reads" not in said
    assert not (host.base / "current").exists()
    assert any("verify --recursive-errors=no" in c for c in host.calls())


def test_the_copy_of_the_token_that_is_not_there_is_not_an_ok(host: Host) -> None:
    assert host.install()[0] == 0
    give_secrets(host)
    token = "123456:" + "a" * 35 + "\n"
    code, said = host.admin("telegram-token", stdin=token, FAKE_CREDENTIALS="elsewhere")
    assert code == 1 and "NOT CHECKED: cayi-notify sees its bot token" in said
    assert "cannot read it" not in said


@pytest.mark.parametrize(
    ("wrong", "verdict", "found"),
    [
        # Lo que se niega y no se niega: systemd lo ignoró.
        ("ignored", OURS, "FAIL: cayi-alarms-fetch.service REACHES 127.0.0.1"),
        ("network", OURS, "FAIL: cayi-alarms.service REACHES 192.0.2.1: PrivateNetwork= alone"),
        ("read:{etc}/cayi-notify/healthcheck-url", OURS, "FAIL: cayi-alarms.service READS "),
        ("write:{state}/seen", OURS, "FAIL: cayi-alarms.service WRITES in "),
        # I-2: lo que solo pone la jaula: antes, un ProtectSystem= ignorado pasaba.
        ("system", OURS, "FAIL: cayi-alarms.service REACHES {host}/run/cayi-jail."),
        ("status", OURS, "FAIL: cayi-notify.service runs with nnp=0,capbnd=0,seccomp=2"),
        # I-8 e I-9: lo que cierra InaccessiblePaths= en las dos con red.
        ("paths", OURS, "FAIL: cayi-notify.service REACHES {host}/var/lib/cayi-alarms/seen: its"),
        ("paths", OURS, "FAIL: cayi-alarms-fetch.service REACHES /dev/shm: its Inacces"),
        # I-1: los sockets unix del host, por donde "sin red" aún se podía sacar algo.
        ("unix", OURS, "FAIL: cayi-alarms.service REACHES {host}/run/systemd/journal/stdout: "
                       "RestrictAddressFamilies=none does not block it"),
        ("paths", OURS, "FAIL: cayi-alarms-prune.service REACHES {host}/run/dbus/system_bus_"
                        "socket: InaccessiblePaths= alone does not block it"),
        ("io_uring", OURS, "FAIL: cayi-alarms.service REACHES system call 425: its SystemCallFi"),
        ("exdev", OURS, "FAIL: cayi-alarms.service cannot link from live/tmp/"),
        ("ops", OURS, "FAIL: ops READS "),
        # Lo que hace falta y corta la jaula.
        ("dns", OURS, "FAIL: cayi-notify.service cannot resolve api.telegram.org: OUR BLOCK"),
        ("cut", OURS, "FAIL: cayi-notify.service does not reach api.telegram.org (no-answer(curl:7)"
                      "): OUR BLOCK, its IPAddressDeny= list"),
        ("jail", OURS, "FAIL: cayi-alarms-fetch.service does not reach hc-ping.com (no-answer("
                       "curl:7)): OUR BLOCK, something else in its jail"),
        # Telegram, caído, pero además su nombre no se resuelve dentro y fuera sí: es nuestro.
        ("dns down:api.telegram.org", OURS, "FAIL: cayi-notify.service cannot resolve api.tele"),
        # Caído, pero sin un control que lo diga: no se sabe de quién es.
        ("down:api.telegram.org mute:api.telegram.org", OURS,
         "NOT CHECKED: cayi-notify.service and api.telegram.org: 'no-answer(curl:28)'"),
        # Lo que está caído fuera y hace falta: basta con repetir.
        ("down:api.hyperliquid.xyz", OUTSIDE, "FAIL (outside): api.hyperliquid.xyz does not"),
        ("no-dns", OUTSIDE, "FAIL (outside): nothing here resolves hc-ping.com"),
        # Lo que no se pudo mirar: el control tampoco pasa, o la sonda no acabó.
        ("broken", OURS, "NOT CHECKED: cayi-notify.service and 127.0.0.1"),
        # Sin camino a ninguna red privada no hay con qué medir la lista; y el propio servidor
        # siempre se alcanza sin ella.
        ("noway:10.255.255.254 noway:172.31.255.254 noway:192.168.255.254", OURS,
         "NOT CHECKED: cayi-notify.service and the private networks: none of 10.255.255.254"),
        ("noway:127.0.0.1", OURS, "NOT CHECKED: cayi-notify.service and 127.0.0.1"),
        # N3: sin la jaula sí se llega: camino hay, y no se ha medido qué lo corta.
        ("lost:10.255.255.254", OURS, "NOT CHECKED: cayi-notify.service and 10.255.255.254"),
        ("cut-short", OURS, "NOT CHECKED: cayi-notify.service and api.telegram.org"),
        ("socket", OURS, "NOT CHECKED: cayi-alarms.service and 192.0.2.1"),
        ("no-read", OURS, "NOT CHECKED: cayi-alarms.service cannot read "),
        ("no-write", OURS, "NOT CHECKED: cayi-notify.service cannot write in "),
        # Con algo nuestro y algo de fuera a la vez, manda lo nuestro: repetir no lo arregla.
        ("ignored down:hc-ping.com", OURS, "FAIL (outside): hc-ping.com does not answer"),
    ],
)  # fmt: skip
def test_a_jail_that_does_not_hold_or_was_not_checked_undoes_the_install(
    host: Host, wrong: str, verdict: str, found: str
) -> None:
    wrong = wrong.format(etc=host.root / "etc", state=host.state)
    code, said = host.install(FAKE_JAIL=wrong)
    assert code == 1
    assert found.format(host=host.root) in said, said
    assert verdict in said and "first install undone" in said
    assert "ok: the jails, checked" not in said
    assert not any("enable --now cayi-alarms.timer" in c for c in host.calls())
    assert not (host.base / "current").exists()


def test_a_blind_test_cycle_says_who_cuts_the_candles(host: Host) -> None:
    # Con Hyperliquid caído, el ciclo de prueba sale ciego antes de llegar a las jaulas: también
    # ahí se dice si es de fuera o nuestro.
    code, said = host.install(FAKE_CYCLE="blind", FAKE_JAIL="down:api.hyperliquid.xyz")
    assert code == 1 and "the test cycle failed (exit-code, exit 3)" in said
    assert "FAIL (outside): api.hyperliquid.xyz does not answer" in said


def test_a_network_without_a_way_and_a_slow_journal_do_not_undo_the_install(host: Host) -> None:
    # I-4: con una ruta `blackhole`, ni el control llega; y una sonda que no acabó se repite.
    no_way = "noway:10.255.255.254 noway:169.254.169.254 cut-once"
    code, said = host.install(FAKE_JAIL=no_way)
    assert code == 0, said
    assert "this server has no way to 10.255.255.254 (other) 169.254.169.254 (other)" in said
    good = lines(said, "ok: cayi-notify.service does not reach 127.0.0.1")
    assert len(good) == 1 and "172.31.255.254" in good[0] and "10.255" not in good[0]
    assert said.count("did not finish: once more") == 1
    # Aunque el control no llegue, si la jaula deja pasar es un fallo.
    code, said = host.install(FAKE_JAIL="ignored " + no_way)
    assert code == 1 and "REACHES 172.31.255.254" in said


@pytest.mark.parametrize(("how", "why"), [("sys", "(SIGSYS)"), ("socket", "(EAFNOSUPPORT")])
def test_a_cycle_that_its_jail_cuts_says_so(host: Host, how: str, why: str) -> None:
    # RestrictAddressFamilies=none y sin io_uring solo se prueban con un ciclo real en el servidor.
    code, said = host.install(FAKE_CYCLE=how)
    assert code == 1 and "the test cycle failed" in said
    [hint] = lines(said, "THE JAIL CUT IT")
    assert why in hint
    assert not lines(host.install(FAKE_CYCLE="blind")[1], "THE JAIL CUT IT")


def test_ops_looks_without_root_and_is_told_what_it_cannot_see(host: Host) -> None:
    assert host.install()[0] == 0
    assert "usermod --append --groups cayi-alarms,systemd-journal ops" in host.calls()
    before = len(host.calls())
    code, said = host.admin("status", FAKE_EUID="1000")
    assert code == 3, said
    assert "last live cycle: success (exited 0)" in said
    assert "only root can see it" in said and "status --root" in said
    # No está en el grupo del journal (aquí corre quien pasa los tests): lo dice, no calla.
    assert "cannot read it, it is not in the group systemd-journal" in said
    assert not any(c.startswith("runuser") for c in host.calls()[before:])
    # Sin el grupo del vivo, tampoco dice "none yet", que sería mentira.
    host.state.chmod(0o600)
    try:
        code, said = host.admin("status", FAKE_EUID="1000")
    finally:
        host.state.chmod(0o750)
    assert code == 3 and "last live cycle: cannot look" in said and "none yet" not in said
    for order in ("check", "test", "routes", "rearm"):
        code, said = host.admin(order, FAKE_EUID="1000")
        assert code == 1 and "run it as root" in said


def test_the_check_order_runs_on_an_installed_server(host: Host) -> None:
    assert host.install()[0] == 0
    code, said = host.admin("check")  # aún sin el token ni routes.json: no está todo comprobado
    assert code == 3 and len(lines(said, "jails: NOT CHECKED YET")) == 2, said
    give_secrets(host)
    code, said = host.admin("check")
    assert code == 0 and "ok: the jails, checked" in said and "ok: jails: all checked" in said, said
    code, said = host.admin("check", FAKE_JAIL="ignored")
    assert code == 1 and "ok: the jails, checked" not in said
    code, said = host.admin("status", FAKE_EUID="1000")
    assert code == 3 and "jails: NOT RIGHT" in said
    code, said = host.admin("check", FAKE_JAIL="down:api.hyperliquid.xyz")
    assert code == 2 and "repeat later" in said


def give_secrets(host: Host) -> None:
    """Pone el token y routes.json, que en la primera instalación aún no están."""
    (host.root / "etc/cayi-notify/telegram-token").write_text("1:x\n")
    (host.root / "etc/cayi-notify/routes.json").write_text("{}\n")


def test_what_does_not_answer_outside_waits_and_status_says_so_until_it_is_checked(
    host: Host,
) -> None:
    # I-3 y P1. Telegram no contesta, ni sin la jaula: se repite solo eso y, si sigue, se instala
    # con lo que falta apuntado. `status` no lo da por bueno hasta que se compruebe.
    down = "down:api.telegram.org"
    code, said = host.install(FAKE_JAIL=down)
    assert code == 0, said
    assert "WARNING: jails: nothing of ours fails" in said
    assert "ok: the jails, checked" not in said
    assert said.count("only that, again in 30 s") == 2
    assert host.calls().count("systemctl enable --now cayi-alarms.timer cayi-alarms-prune.timer")
    tried = "that cayi-notify.service reaches api.telegram.org"
    token = "who reads"
    for as_who in ({"FAKE_EUID": "1000"}, {}):
        code, said = host.admin("status", FAKE_JAIL=down, **as_who)
        assert code == 3, said
        later = lines(said, "jails: NOT CHECKED YET")
        assert [tried in line for line in later] == [True, False, False]
        assert all(token in line for line in later[1:])
        assert ("only root can test the jails: deploy-alarms.sh check" in said) == bool(as_who)
    # Como root lo vuelve a probar, y solo eso; lo del token sigue faltando.
    before = len(host.calls())
    code, said = host.admin("status")
    probes = [c for c in host.calls()[before:] if c.startswith("systemctl start cayi-probe")]
    assert code == 3 and "ok: cayi-notify.service reaches api.telegram.org" in said
    assert len(probes) == 1 and tried not in said and token in said
    # Con el token puesto ya se puede mirar todo, y entonces ops lo ve bien.
    give_secrets(host)
    code, said = host.admin("status", FAKE_EUID="1000")
    assert code == 3
    code, said = host.admin("status")
    assert code == 0 and "ok: jails: all checked" in said, said
    code, said = host.admin("status", FAKE_EUID="1000")
    assert code == 0 and "ok: jails: all checked" in said, said
    # Lo comprobado en una versión no vale para otra, y sin apunte no se sabe.
    record = host.base / "jails-checked"
    record.write_text(record.read_text().replace(COMMIT, NEXT))
    for _ in range(2):
        code, said = host.admin("status", FAKE_EUID="1000")
        assert code == 3 and "there is no check of the version installed" in said
        record.unlink(missing_ok=True)


def test_what_comes_back_while_it_waits_is_checked(host: Host) -> None:
    # Cuatro intentos: la sonda y, al no llegar, sus dos controles y otra vez dentro.
    code, said = host.install(FAKE_JAIL="down4:api.telegram.org")
    assert code == 0 and "WARNING: jails" not in said, said
    assert said.count("only that, again in 30 s") == 1
    assert "ok: cayi-notify.service reaches api.telegram.org" in said


@pytest.mark.parametrize(
    ("wrong", "code", "found"),
    [
        ("", 0, "ok: the jails, checked"),
        ("ignored", 1, "cayi-notify is running, but the check of the jails fails"),
        ("down:api.hyperliquid.xyz", 2, "cayi-notify is running with what you gave it"),
        ("down:hc-ping.com", 3, "cayi-notify is running with what you gave it"),
    ],
)
def test_putting_the_token_tells_our_block_from_something_down(
    host: Host, wrong: str, code: int, found: str
) -> None:
    assert host.install()[0] == 0
    give_secrets(host)
    token = "123456:" + "a" * 35
    got, said = host.admin("telegram-token", stdin=token + "\n", FAKE_JAIL=wrong)
    assert got == code and found in said, said
    assert token not in said


# --- El correo -------------------------------------------------------------------------------

ACCOUNT = {
    "server": "smtp.example.com:465",
    "user": "sender@example.com",
    "password": 'a "very" \\ odd=one',
    "from": "sender@example.com",
    "to": "reader@example.com",
}
PRIVATE = [v for k, v in ACCOUNT.items() if k != "server"]


def account(**changes: str) -> str:
    """La cuenta como la manda deploy-alarms.sh por la entrada."""
    return "".join(f"{k}={v}\n" for k, v in {**ACCOUNT, **changes}.items())


def with_email(host: Host) -> None:
    """Un servidor instalado, con el bot y con la cuenta de correo puesta."""
    assert host.install()[0] == 0
    give_secrets(host)
    routes = {"v": 1, "routes": {"alarms": {"urgent": "alarms", "quiet": "alarms"}}}
    (host.root / "etc/cayi-notify/routes.json").write_text(json.dumps(routes))
    code, said = host.admin("email-credentials", stdin=account())
    assert code == 0, said
    assert "ok: the mail server takes the login" in said
    assert not any(p in said for p in PRIVATE)


def test_without_an_account_the_credential_is_there_and_empty_and_nothing_is_probed(
    host: Host,
) -> None:
    code, said = host.install()
    assert code == 0, said
    path = host.root / "etc/cayi-notify/email"
    # Sin el archivo, LoadCredential= no dejaría arrancar al repartidor.
    assert path.read_text() == "" and path.stat().st_mode & 0o777 == 0o600
    unit = (host.root / "etc/systemd/system/cayi-notify.service").read_text()
    assert f"LoadCredential=email:{path}\n" in unit
    give_secrets(host)
    code, said = host.admin("check")
    assert code == 0 and "ok: jails: all checked" in said, said
    assert "smtp" not in said
    assert host.admin("telegram-token", stdin="123456:" + "a" * 35 + "\n")[0] == 0
    code, said = host.admin("test")
    assert code == 0 and "email" not in said, said
    # Reinstalar no toca una cuenta ya puesta.
    path.write_text(account())
    assert host.install()[0] == 0
    assert path.read_text() == account()


def test_putting_the_account_turns_email_on_and_shows_nothing_private(host: Host) -> None:
    with_email(host)
    folder = host.root / "etc/cayi-notify"
    assert (folder / "email").read_text() == account()
    assert (folder / "email").stat().st_mode & 0o777 == 0o600
    assert not (folder / ".email.new").exists()
    # Un routes.json de antes del correo lo recibe encendido.
    routes = json.loads((folder / "routes.json").read_text())
    assert routes["routes"]["alarms"]["email"] is True
    assert routes["email"].endswith("/opt/cayi-alarms/current/notify/email.sh")
    # Ni en lo que se pide a otras órdenes ni en ninguna línea expandida de los scripts de root.
    seen = "\n".join(host.calls()) + host.trace.read_text()
    assert not any(p in seen for p in PRIVATE)
    # Uno que ya dice que no, se respeta.
    routes["routes"]["alarms"]["email"] = False
    (folder / "routes.json").write_text(json.dumps(routes))
    assert host.admin("email-credentials", stdin=account())[0] == 0
    assert json.loads((folder / "routes.json").read_text()) == routes


@pytest.mark.parametrize(
    "bad",
    [
        account(to="not an address"),
        account(password=""),
        account(server="smtp.example.com"),
        account()[:-1],  # cortada: sin su salto final
        "",
    ],
)
def test_a_bad_account_changes_nothing(host: Host, bad: str) -> None:
    with_email(host)
    before = len(host.calls())
    code, said = host.admin("email-credentials", stdin=bad)
    assert code == 1 and "nothing changed" in said
    assert not any(p in said for p in PRIVATE)
    folder = host.root / "etc/cayi-notify"
    assert (folder / "email").read_text() == account() and not (folder / ".email.new").exists()
    assert not any("restart cayi-notify" in c for c in host.calls()[before:])


def leftovers(host: Host) -> list[str]:
    """Lo que hay en las carpetas de secretos y no es un archivo ya puesto en su sitio."""
    folders = (host.root / "etc/cayi-notify", host.root / "etc/cayi-alarms")
    known = {"telegram-token", "healthcheck-url", "email", "routes.json"}
    return sorted(p.name for f in folders for p in f.iterdir() if p.name not in known)


@pytest.mark.parametrize("how", ["not json", "no alarms", "refused", "cut"])
def test_an_account_that_cannot_be_put_is_not_left_behind(host: Host, how: str) -> None:
    # Hallazgo 1 de la revisión del correo: quedaba entera en .email.new, con "nothing changed".
    assert host.install()[0] == 0
    give_secrets(host)
    routes = host.root / "etc/cayi-notify/routes.json"
    good = '{"v":1,"routes":{"alarms":{}}}\n'
    routes.write_text({"not json": "{", "no alarms": "{}"}.get(how, good))
    if how == "refused":
        (host.base / "current/bin/cayi-notify").write_text("#!/usr/bin/env bash\nexit 1\n")
    before = routes.read_text()
    code, said = host.admin("email-credentials", stdin=account(), CUT="1" if how == "cut" else "")
    assert code == 1
    if how != "cut":
        assert "nothing changed" in said and routes.read_text() == before
    assert (host.root / "etc/cayi-notify/email").read_text() == ""
    assert leftovers(host) == []


@pytest.mark.parametrize(
    ("order", "stdin"),
    [
        (["telegram-token"], "123456:" + "a" * 35),
        (["healthcheck", "alarms"], "https://hc-ping.com/" + "b" * 12),
        (["routes"], '{"v":1}'),
        (["email-credentials"], account()[:-1]),
    ],
)
def test_no_secret_is_left_half_put_if_the_last_step_fails(
    host: Host, order: list[str], stdin: str
) -> None:
    assert host.install()[0] == 0
    (host.bin / "mv").write_text("#!/usr/bin/env bash\nexit 1\n")
    (host.bin / "mv").chmod(0o755)
    code, said = host.admin(*order, stdin=stdin + "\n")
    assert code == 1, said
    assert leftovers(host) == []


def test_an_account_the_server_refuses_fails_and_leaves_telegram_running(host: Host) -> None:
    with_email(host)
    refused = "not working: the server refuses the login (SMTP 535 5.7.8, curl 67)"
    code, said = host.admin("email-credentials", stdin=account(), FAKE_EMAIL=refused)
    assert code == 1 and refused in said and "Telegram goes on as before" in said
    # Con lo demás (el token, las rutas, instalar) se dice, pero no falla ni vuelve atrás.
    token = "123456:" + "a" * 35 + "\n"
    code, said = host.admin("telegram-token", stdin=token, FAKE_EMAIL=refused)
    assert code == 0 and refused in said, said
    code, said = host.install(FAKE_EMAIL=refused)
    assert code == 0 and "WARNING: Telegram goes on without email" in said, said
    code, said = host.admin("test", FAKE_EMAIL=refused)
    assert code == 1 and "ok: Telegram took the test message" in said
    assert "the test email did not go out (above). Telegram is fine" in said
    # Si ya fallaba, el repartidor no lo repite: se enseña cuándo lo dijo y por qué.
    for old in (host.state / "outbox/alarms").glob("test*.json"):
        old.unlink()  # el id es la hora en segundos, y aquí caben dos órdenes en uno
    code, said = host.admin("test", FAKE_EMAIL=refused, FAKE_QUIET="1")
    assert (
        code == 1
        and f"2026-12-20T03:00:00+0000 north cayi-notify[7]: cayi-notify: email: {refused}" in said
    )


def test_the_test_order_goes_through_both_and_email_off_empties_the_account(host: Host) -> None:
    with_email(host)
    code, said = host.admin("test")
    assert code == 0 and "ok: the mail server took the test email" in said, said
    [sent] = (host.state / "outbox/alarms").glob("test*.json")
    envelope = json.loads(sent.read_text())
    assert envelope["text"] == f"test {sent.stem}: the alarms reach this chat"
    assert envelope["text_pub"] == f"test {sent.stem}: the alarms reach this inbox"
    code, said = host.admin("email-off")
    assert code == 0 and "ok: no email" in said, said
    path = host.root / "etc/cayi-notify/email"
    assert path.read_text() == "" and path.stat().st_mode & 0o777 == 0o600
    assert host.calls().count("systemctl restart cayi-notify.service") >= 2
    # routes.json, como antes del correo: una versión que no lo conoce se niega a arrancar si lo ve.
    routes = path.parent / "routes.json"
    assert json.loads(routes.read_text()) == {
        "v": 1, "routes": {"alarms": {"urgent": "alarms", "quiet": "alarms"}}
    }  # fmt: skip
    # Y volver a ponerlo lo enciende otra vez.
    assert host.admin("email-credentials", stdin=account())[0] == 0
    assert json.loads(routes.read_text())["routes"]["alarms"]["email"] is True


@pytest.mark.parametrize("current_is_good", [True, False])
def test_email_off_says_what_it_did_when_the_new_routes_are_refused(
    host: Host, current_is_good: bool
) -> None:
    # Segunda mirada, D: decía "nothing changed" con la cuenta ya vaciada, y seguía mandando.
    with_email(host)
    routes = host.root / "etc/cayi-notify/routes.json"
    before = routes.read_text()
    refuses = 'grep -q email "$3"' if current_is_good else "false"
    (host.base / "current/bin/cayi-notify").write_text(f"#!/usr/bin/env bash\n{refuses}\n")
    calls = len(host.calls())
    code, said = host.admin("email-off")
    assert (host.root / "etc/cayi-notify/email").read_text() == ""
    assert routes.read_text() == before and leftovers(host) == []
    assert "nothing changed" not in said
    restarted = "systemctl restart cayi-notify.service" in host.calls()[calls:]
    # Lo que para el correo es reiniciar sin cuenta. Con un routes.json malo, Telegram no volvería.
    assert restarted == current_is_good
    if current_is_good:
        assert code == 0 and "ok: no email" in said and "routes.json still names email" in said
    else:
        assert code == 1 and "ok: no email" not in said
        assert "was NOT restarted" in said and "goes on mailing" in said


def test_email_off_with_a_routes_file_nobody_can_read(host: Host) -> None:
    with_email(host)
    (host.root / "etc/cayi-notify/routes.json").write_text("{")
    (host.base / "current/bin/cayi-notify").write_text("#!/usr/bin/env bash\nexit 1\n")
    calls = len(host.calls())
    code, said = host.admin("email-off")
    assert code == 1 and "the account is gone from here" in said and "was NOT restarted" in said
    assert (host.root / "etc/cayi-notify/email").read_text() == ""
    assert not any("restart" in c for c in host.calls()[calls:])


@pytest.mark.parametrize(
    ("wrong", "code", "found"),
    [
        ("", 0, "ok: cayi-notify.service reaches smtp:smtp.example.com:465"),
        # Caído también sin la jaula, o un nombre mal escrito: queda pendiente, como Telegram. Que
        # no se resuelva este nombre no dice que falle el DNS del servidor (sería un 2).
        ("down:smtp.example.com:465", 3, "smtp:smtp.example.com:465 does not answer, not even"),
        ("no-name:smtp.example.com:465", 3, "is it well written?"),
        ("cut", 1, "does not reach smtp:smtp.example.com:465 (no-answer(curl:7)): OUR BLOCK"),
    ],
)
def test_the_mail_server_is_probed_like_telegram_once_there_is_an_account(
    host: Host, wrong: str, code: int, found: str
) -> None:
    with_email(host)
    got, said = host.admin("check", FAKE_JAIL=wrong)
    assert got == code and found in said, said
    if code == 3:
        got, said = host.admin("status", FAKE_EUID="1000")
        later = "jails: NOT CHECKED YET: that cayi-notify.service reaches smtp:smtp.example.com:465"
        assert got == 3 and later in said
        assert host.install(FAKE_JAIL=wrong)[0] == 0  # no vuelve atrás por eso


@pytest.mark.parametrize("unit", UNITS)
def test_the_probe_runs_in_the_same_jail_but_for_what_it_measures(unit: str) -> None:
    # La copia es la unidad, línea a línea, menos lo que ejecuta: si perdiera una línea de la
    # jaula, se probaría otra.
    text = (SERVER / f"{unit}.service").read_text()

    def copy(drop: str, without: str = "") -> list[str]:
        script = f'source "{SERVER}/jails.sh"; probe_unit_text "$1" "$2" udp:1.2.3.4 read:/x'
        done = subprocess.run(
            ["bash", "-c", script, "_", drop, without],
            input=text, capture_output=True, text=True, check=True,
        )  # fmt: skip
        return [line for line in done.stdout.splitlines() if line and not line.startswith("#")]

    def settings(lines: list[str]) -> list[str]:
        return [line for line in lines if re.match(r"[A-Za-z]+=", line)]

    joined = re.sub(r"\\\n\s*", "", text)
    runs = re.compile(
        r"(Exec\w+|Type|Restart(Sec)?|TimeoutStartSec|Requires|WantedBy)=|"
        r"(IPAddress\w+)="
    )
    kept = [line for line in settings(joined.splitlines()) if not runs.match(line)]
    lists = [line for line in settings(joined.splitlines()) if line.startswith("IPAddress")]
    assert lists
    tail = ["Type=oneshot", "TimeoutStartSec=60s",
            "ExecStart=/opt/cayi-alarms/current/jail-probe.sh udp:1.2.3.4 read:/x"]  # fmt: skip
    jail = settings(copy(""))
    assert sorted(jail) == sorted(kept + lists + tail) and jail[-3:] == tail
    assert sorted(settings(copy("IPAddressDeny IPAddressAllow"))) == sorted(kept + tail)
    if unit == "cayi-notify":
        gone = set(jail) - set(settings(copy("", "telegram-token")))
        assert gone == {"LoadCredential=telegram-token:/etc/cayi-notify/telegram-token"}


def test_the_probe_tells_what_it_could_do_with_files(tmp_path: Path) -> None:
    # Lo que se puede probar aquí sin red ni jaula; los EPERM de IPAddressDeny=, en el servidor.
    shut = tmp_path / "shut"
    shut.mkdir()
    (tmp_path / "file").write_text("x")
    shut.chmod(0)
    tests = {
        f"read:{tmp_path}": "read",
        f"read:{tmp_path}/file": "read",
        f"read:{shut}": "refused",
        f"read:{shut}/x": "refused",
        f"read:{tmp_path}/nope": "missing",
        f"write:{tmp_path}": "wrote",
        f"write:{shut}": "refused",
        f"link:{tmp_path}/a:{tmp_path}": "linked",
        f"link:{tmp_path}/a:{shut}": "refused",
        f"unix:{tmp_path}/nope": "missing",
        "syscall:425": "allowed",
        "nonsense": "other",
    }
    try:
        done = subprocess.run(["bash", str(SERVER / "jail-probe.sh"), *tests], text=True,
                              capture_output=True, check=True)  # fmt: skip
    finally:
        shut.chmod(0o700)
    assert done.stdout.splitlines() == [f"probe {k} {v}" for k, v in tests.items()] + ["probe done"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a", "file", "shut"]
    assert not list((tmp_path / "a").iterdir())


# --- El DNS del servidor ---------------------------------------------------------------------


def test_the_two_units_with_network_deny_the_same_networks() -> None:
    def lists(unit: str) -> list[str]:
        text = (SERVER / f"{unit}.service").read_text()
        return re.findall(r"^IPAddress(?:Deny|Allow)=.*$", text, re.M)

    denied = "localhost link-local multicast 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16"
    assert lists("cayi-alarms-fetch") == lists("cayi-notify") == [
        f"IPAddressDeny={denied} 100.64.0.0/10 fc00::/7",
        "IPAddressAllow=127.0.0.53",
    ]  # fmt: skip
    for unit in ("cayi-alarms", "cayi-alarms-prune"):
        assert lists(unit) == ["IPAddressDeny=any"]


@pytest.mark.parametrize(
    ("resolv", "denied"),
    [
        ("nameserver 127.0.0.53\noptions edns0\n", ""),
        ("nameserver 1.1.1.1\nnameserver 2606:4700:4700::1111\n", ""),
        ("# nameserver 10.0.0.2\nnameserver 9.9.9.9\n", ""),
        ("nameserver 10.0.0.2\n", "10.0.0.2"),
        # Con uno bueno basta: glibc prueba los tres primeros.
        ("nameserver 169.254.169.253\nnameserver 1.1.1.1\n", "WARNING 169.254.169.253"),
        (
            "nameserver 10.0.0.1\nnameserver 10.0.0.2\nnameserver 10.0.0.3\nnameserver 1.1.1.1\n",
            "10.0.0.1, 10.0.0.2, 10.0.0.3",
        ),
        ("nameserver fe80::1%eth0\nnameserver fd00::53\n", "fe80::1, fd00::53"),
        ("nameserver 100.100.100.100\n", "100.100.100.100"),
        ("search example.com\n", "127.0.0.1"),  # sin ninguno, glibc pregunta a 127.0.0.1
    ],
)
def test_install_refuses_a_dns_its_units_could_not_reach(
    host: Host, resolv: str, denied: str
) -> None:
    (host.root / "etc/resolv.conf").write_text(resolv)
    code, said = host.install()
    if not denied or denied.startswith("WARNING"):
        assert code == 0, said
        warned = lines(said, "WARNING: cayi-")
        assert len(warned) == (2 if denied else 0)
        assert all(f"cannot use {denied.removeprefix('WARNING ')} (in" in w for w in warned)
        return
    assert code == 1
    assert f"the DNS of this server ({denied}, in " in said and "IPAddressAllow=" in said
    # Antes de tocar nada: ni usuarios, ni carpetas, ni código.
    assert not host.state.exists() and not host.base.exists()
    assert (host.root / "users").read_text() == "ops\n"


@pytest.mark.parametrize("resolv", [None, "nameserver not-an-ip\n"])
def test_install_refuses_when_it_cannot_tell_the_dns(host: Host, resolv: str | None) -> None:
    path = host.root / "etc/resolv.conf"
    path.unlink()
    if resolv is not None:
        path.write_text(resolv)
    code, said = host.install()
    assert code == 1 and "cannot tell whether" in said and "Nothing changed" in said
    assert not host.state.exists()
