"""Las unidades de los grabadores de north, y sus scripts de root enteros en un servidor de juguete.

El servidor, en tests/recorders_host.py. Lo que más importa: que actualizar no cueste mark, que lo
grabado no se toque pase lo que pase, y que un fallo en cualquier paso deje lo que había. Las jaulas
de verdad solo se prueban en el servidor (server/cayi-recorder/common.sh, `check_jails`).
"""

import fcntl
import os
import re
import shutil
import subprocess
from pathlib import Path

import pandas as pd
import pytest

from alarms_host import COMMIT, ROOT, checkout
from cayiforge.data.servers import NORTH
from recorders_host import CANDLES, MARK, NEXT, OWNERS, UNITS, Recorders, sent_files

BASE = "cayi-recorder"
SERVER = ROOT / "server" / BASE
URL = "https://hc-ping.com/0123-abcd"


@pytest.fixture
def host(tmp_path: Path) -> Recorders:
    """Un servidor recién puesto a punto, sin las alarmas ni los grabadores."""
    return Recorders(tmp_path)


@pytest.fixture
def working(host: Recorders) -> Recorders:
    """El mismo, ya con los grabadores, y con una actualización lista para instalar (`NEXT`)."""
    code, said = host.install()
    assert code == 0, said
    host.change()
    return host


# --- Las unidades ----------------------------------------------------------------------------


def settings(path: Path) -> dict[str, list[str]]:
    """Las líneas de una unidad, por clave: lo que vale cada vez que sale."""
    found: dict[str, list[str]] = {}
    for line in path.read_text().splitlines():
        if match := re.fullmatch(r"([A-Za-z]+)=(.*)", line):
            found.setdefault(match[1], []).append(match[2])
    return found


@pytest.mark.parametrize("unit", ["cayi-candles", "cayi-mark"])
def test_the_jail_is_the_one_of_cayi_notify(unit: str) -> None:
    ours = settings(SERVER / f"{unit}.service")
    theirs = settings(ROOT / "server/cayi-alarms/cayi-notify.service")
    # Lo que es de cada servicio; lo demás es la jaula, y tiene que ser la misma.
    own = {"Description", "Type", "User", "Group", "SupplementaryGroups", "ExecStart",
           "LoadCredential", "Restart", "RestartSec", "ReadWritePaths", "InaccessiblePaths",
           "UMask", "CPUWeight", "IOWeight", "MemoryHigh", "MemoryMax", "TasksMax",
           "WantedBy"}  # fmt: skip
    for key in theirs.keys() - own:
        assert ours[key] == theirs[key], key
    assert ours["InaccessiblePaths"] == ["-/dev/shm -/run/dbus"]


def test_each_unit_has_what_its_recorder_needs() -> None:
    # README.md de cayi-recorder, "Lo que necesita su unidad"; y lo decidido en docs/servidor.md.
    candles, mark = (settings(SERVER / f"cayi-{u}.service") for u in ("candles", "mark"))
    for unit, user, order in ((candles, CANDLES, "candles"), (mark, MARK, "mark")):
        assert unit["User"] == unit["Group"] == [user]
        assert unit["ExecStart"] == [
            f"/opt/cayi-recorder/current/cayi-recorder {order} --dir /var/lib/hl-recorder"
        ]
        # Una sola ruta: dos serían dos montajes, y link() daría EXDEV.
        assert unit["ReadWritePaths"] == ["/var/lib/hl-recorder"]
        assert unit["UMask"] == ["0022"] and unit["MemorySwapMax"] == ["0"]
        assert "AF_UNIX" in unit["RestrictAddressFamilies"][0]
        # Lo que es del otro, de solo lectura; nunca lo suyo.
        closed = {Path(p).name for line in unit["ReadOnlyPaths"] for p in line.split()}
        assert closed == {d for d, owner in OWNERS.items() if owner != f"{user}:{user}"}
    assert candles["Type"] == ["oneshot"]
    assert 14 * 60 < int(candles["TimeoutStartSec"][0]) < 15 * 60
    assert candles["LoadCredential"] == [
        "healthcheck-url:/etc/cayi-recorder/candles-healthcheck-url",
        "healthcheck-url-extras:/etc/cayi-recorder/extras-healthcheck-url",
    ]
    assert candles["MemoryMax"] == ["64M"] and candles["CPUWeight"] == ["idle"]
    needs = {"Type": "notify", "NotifyAccess": "main", "WatchdogSec": "60", "Restart": "always",
             "RestartSec": "10", "KillMode": "mixed", "TimeoutStopSec": "60", "MemoryMax": "48M",
             "StartLimitIntervalSec": "0", "WantedBy": "multi-user.target",
             "LoadCredential": f"healthcheck-url:/etc/{BASE}/mark-healthcheck-url"}  # fmt: skip
    assert {key: mark.get(key) for key in needs} == {key: [v] for key, v in needs.items()}
    # Frenarlo retrasaría la hora de llegada.
    assert "MemoryHigh" not in mark
    # Más que nadie de los que corren en ese servidor.
    others = [settings(p)["CPUWeight"][0] for p in (ROOT / "server").glob("*/*.service")
              if "CPUWeight=" in p.read_text() and p.name != "cayi-mark.service"]  # fmt: skip
    assert int(mark["CPUWeight"][0]) >= 5 * max(int(w) for w in others if w != "idle")
    # Lejos del segundo 5, el del ciclo de las alarmas.
    assert settings(SERVER / "cayi-candles.timer")["OnCalendar"] == ["*-*-* *:01/15:30"]


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="needs systemd-analyze")
def test_systemd_understands_every_line_of_the_units(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    env = {**os.environ, "XDG_RUNTIME_DIR": str(run_dir)}
    for unit in UNITS:
        text = (SERVER / unit).read_text()
        text = text.replace("/opt/cayi-recorder/current/cayi-recorder", shutil.which("true") or "")
        (tmp_path / unit).write_text(text)
    paths = [str(tmp_path / unit) for unit in UNITS]
    analyze = ["systemd-analyze", "--user"]  # sin él pide escribir en /run/systemd
    done = subprocess.run([*analyze, "verify", "--recursive-errors=no", *paths],
                          env=env, capture_output=True, text=True, check=False)  # fmt: skip
    assert (done.returncode, done.stderr) == (0, "")
    for path in paths:
        if path.endswith(".service"):
            # Un 1,3 aquí es un 1,1 como servicio de sistema, que no comparte su llavero.
            done = subprocess.run([*analyze, "security", "--offline=yes", "--threshold=13", path],
                                  env=env, capture_output=True, text=True, check=False)  # fmt: skip
            assert done.returncode == 0, done.stdout + done.stderr


def test_own_and_adopt_are_still_the_ones_of_the_alarms() -> None:
    def function(path: Path, name: str) -> str:
        found = re.search(rf"^{name}\(\) \{{.*?^\}}$", path.read_text(), re.M | re.S)
        assert found, name
        return found[0]

    ours, theirs = SERVER / "install.sh", ROOT / "server/cayi-alarms/install.sh"
    # Lo único distinto: lo de aquí lo lee cualquiera.
    assert function(ours, "own") == function(theirs, "own").replace("0750", "0755")
    assert function(ours, "adopt") == function(theirs, "adopt")


# --- Instalar y actualizar -------------------------------------------------------------------


def test_a_first_install_leaves_both_recording(host: Recorders) -> None:
    code, said = host.install()
    assert code == 0, said
    assert said.rstrip().endswith(f"installed {COMMIT}") and "WARNING" not in said
    assert host.owner(host.state) == "root:root"
    assert {d: host.owner(host.state / d) for d in OWNERS} == OWNERS
    assert {oct((host.state / d).stat().st_mode & 0o777) for d in (".", *OWNERS)} == {"0o755"}
    assert {p.name: oct(p.stat().st_mode & 0o777) for p in host.etc.iterdir()} == {
        f"{check}-healthcheck-url": "0o600" for check in ("candles", "extras", "mark")
    }
    found = host.installed()
    assert found["enabled"] == "cayi-candles.timer cayi-mark.service"
    assert found["active"] == "cayi-candles.timer" and found["mark runs"] == COMMIT
    # El binario, directo en la carpeta del commit: de ahí sale el `code` de la línea `start`.
    assert (host.base / COMMIT / "cayi-recorder").is_file()
    assert "about 6 minutes" in said
    assert "LoadCredential= works: cayi-candles.service sees its healthcheck-url-extras" in said


def test_root_opens_nothing_inside_the_recorders_folders(working: Recorders) -> None:
    code, said = working.install(NEXT)
    assert code == 0, said
    assert working.admin("healthcheck", "mark", stdin=f"{URL}\n")[0] == 0
    inner = re.compile(rf"(?<![:\w]){re.escape(str(working.state))}/({'|'.join(OWNERS)})/")
    orders = re.split(r"\n(?=\++ )", working.trace.read_text())
    assert len(orders) > 100
    opened = [
        o
        for o in orders
        if inner.search(o) and not re.match(r"\++ (as_user|runuser|printf|echo) ", o)
    ]
    # Los nombres de las pruebas de las jaulas, que root solo escribe en su unidad.
    assert [o for o in opened if "probe" not in o] == []


def test_an_update_seals_the_old_one_and_touches_the_mark_the_last(working: Recorders) -> None:
    before = working.recorded()
    lines = working.mark_lines()
    working.log.unlink()
    code, said = working.install(NEXT)
    assert code == 0 and "the change cost " in said, said
    assert working.installed()["mark runs"] == NEXT
    # Todo lo que tarda o puede fallar va antes: hasta entonces graba el de antes.
    calls = working.calls()
    restart = calls.index("systemctl restart --no-block cayi-mark.service")
    assert calls.count(calls[restart]) == 1
    assert max(i for i, c in enumerate(calls) if "cayi-probe" in c) < restart
    assert calls.index("systemctl start cayi-candles.service") < restart
    assert not any(re.search(r"systemctl (stop|disable).*cayi-mark", c) for c in calls)
    # Lo sellado sigue igual, y del mark no falta ninguna línea.
    after = working.recorded()
    assert before.items() <= after.items()
    assert working.mark_lines()[: len(lines)] == lines


def test_the_same_version_again_changes_nothing_but_the_process(host: Recorders) -> None:
    assert host.install()[0] == 0
    found = host.installed()
    code, said = host.install()
    assert code == 0 and "already there and identical" in said, said
    again = host.installed()
    for one in (found, again):  # la hora de la comprobación
        one["checked"] = re.sub(r"(?m)^at .*$", "", one["checked"])
    assert again == found


def test_only_the_current_version_and_the_previous_one_are_kept(working: Recorders) -> None:
    third = "e2" * 20
    assert working.install(NEXT)[0] == 0
    working.change()
    code, said = working.install(third)
    assert code == 0, said
    assert {p.name for p in working.base.iterdir()} == {NEXT, third, "current", "jails-checked"}


def test_repeating_a_version_does_not_delete_the_previous_one(working: Recorders) -> None:
    assert working.install(NEXT)[0] == 0
    assert working.install(NEXT)[0] == 0
    assert (working.base / COMMIT / "cayi-recorder").is_file()


# Lo que falla, y si para entonces ya se había reiniciado el mark.
BROKEN = [
    ("crashed", "the binary does not run here", None),
    ("lost", "did not record: 1m", False),
    ("refused", "the pass failed (exit 159)", False),
    ("killed", "the pass failed (exit 137)", False),
    ("dead", "did not start again", True),
    ("silent", "wrote no price in 30 s", True),
]


@pytest.mark.parametrize(("mode", "why", "touched"), BROKEN)
def test_a_bad_update_goes_back_and_the_old_one_records(
    working: Recorders, mode: str, why: str, touched: bool | None
) -> None:
    before, recorded = working.installed(), working.recorded()
    pid = (working.root / "mark.pid").read_text()
    working.build(mode)
    code, said = working.install(NEXT)
    assert code == 1 and why in said, said
    assert working.installed() == before
    assert recorded.items() <= working.recorded().items()
    assert said.count("rolling back") == (touched is not None)
    # Si falla antes del mark, el de antes ni se entera.
    assert ((working.root / "mark.pid").read_text() == pid) == (not touched)
    if touched is not None:
        assert f"back on {COMMIT}" in said and "NOT fully" not in said
        assert ("the mark recorder was not touched (active" in said) == (not touched)
    if touched:
        assert said.count("writes prices") == 1  # el de antes, comprobado también


@pytest.mark.parametrize(("mode", "why", "touched"), BROKEN)
def test_a_bad_first_install_is_undone(
    host: Recorders, mode: str, why: str, touched: bool | None
) -> None:
    host.build(mode)
    code, said = host.install()
    assert code == 1 and why in said, said
    assert host.installed() == {"current": "none", "checked": "nothing", "enabled": "",
                                "active": "", "mark runs": ""}  # fmt: skip
    assert ("first install undone" in said) == (touched is not None)
    host.build("good")
    assert host.install(NEXT)[0] == 0


def test_a_pass_with_all_the_candles_is_enough_and_says_what_failed(working: Recorders) -> None:
    working.build("partial")
    code, said = working.install(NEXT)
    assert code == 0, said
    warning = said[said.index("WARNING: all the candles were recorded") :]
    assert warning.splitlines()[1] == "funding: HTTP 500"


def test_what_cannot_be_sealed_is_said_but_goes_on_recording(working: Recorders) -> None:
    working.build("unsealed")
    code, said = working.install(NEXT)
    assert code == 0 and "WARNING: the mark is recorded, but it cannot be sealed" in said, said


def changing_orders(host: Recorders) -> list[str]:
    """Lo que una instalación buena le pide a systemd que cambie, una vez cada cosa."""
    host.log.unlink()
    assert host.install(NEXT)[0] == 0
    asks = ("show", "is-", "cat", "list-", "start cayi-probe", "reset-failed")
    orders = [c.removeprefix("systemctl ") for c in host.calls() if c.startswith("systemctl ")]
    return list(dict.fromkeys(o for o in orders if not o.startswith(asks)))


def test_whatever_systemd_refuses_the_old_one_comes_back(tmp_path: Path) -> None:
    def fresh(name: str) -> Recorders:
        (tmp_path / name).mkdir()
        host = Recorders(tmp_path / name)
        assert host.install()[0] == 0
        host.change()
        return host

    orders = changing_orders(fresh("good"))
    assert "restart --no-block cayi-mark.service" in orders and "daemon-reload" in orders
    for n, order in enumerate(orders):
        host = fresh(f"fails-{n}")
        before = host.installed()
        code, said = host.install(NEXT, FAKE_FAIL=order)
        assert (host.root / "failed").exists(), order
        if code == 0:  # parar lo que ya puede estar parado no es un fallo
            assert order.startswith("stop ") and host.installed()["mark runs"] == NEXT
            continue
        assert host.installed() == before, (order, said)
        assert said.count("rolling back") == 1 and "NOT fully" not in said


def test_a_cut_connection_leaves_the_old_one_recording(working: Recorders) -> None:
    before = working.installed()
    code, _ = working.install(NEXT, CUT="1")
    assert code != 0 and working.installed() == before


@pytest.mark.parametrize("dies", ['echo "$nothing"', "x=$(false)"])
def test_whatever_kills_the_script_it_goes_back_once(working: Recorders, dies: str) -> None:
    # `set -u` mata a bash sin pasar por la trampa de ERR: la de EXIT tiene que volver atrás. Y un
    # fallo dentro de `$( … )` pasa por la de ERR dos veces, dentro y fuera.
    before = working.installed()
    script = working.sent / "server/cayi-recorder/install.sh"
    text = script.read_text()
    assert text.count("mark_touched=1\n") == 1
    script.write_text(text.replace("mark_touched=1\n", f"mark_touched=1\n{dies}\n"))
    code, said = working.install(NEXT)
    assert code == 1 and said.count("rolling back") == 1, said
    assert working.installed() == before


def test_two_at_once_do_not_step_on_each_other(working: Recorders) -> None:
    before = working.installed()
    with (working.root / "run/cayi-recorder.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for code, said in (
            working.install(NEXT),
            working.uninstall(),
            working.admin("healthcheck", "mark", stdin=f"{URL}\n"),
        ):
            assert code == 1 and "of the recorders is running" in said
    assert working.installed() == before and not (working.base / NEXT).exists()


def test_only_root_can_take_the_lock(host: Recorders) -> None:
    assert host.install()[0] == 0
    assert (host.root / "run/cayi-recorder.lock").stat().st_mode & 0o777 == 0o600


def test_a_reinstall_does_not_give_away_a_file_with_another_name(
    working: Recorders, tmp_path: Path
) -> None:
    assert working.uninstall()[0] == 0
    secret = tmp_path / "secret"
    secret.write_text("x")
    os.link(secret, working.state / "marks/planted")
    (working.root / "owners").write_text("")
    code, said = working.install(NEXT)
    assert code == 1 and "more than one hard link" in said and "planted" in said
    assert not [p for p in working.chowned() if (working.state / "marks") in (p, *p.parents)]
    assert working.installed()["current"] == "none"


def test_a_clock_that_is_not_synchronized_is_said(host: Recorders) -> None:
    code, said = host.install(FAKE_NTP="no")
    assert code == 0 and "WARNING: the clock is not synchronized" in said


def test_if_the_old_one_does_not_come_back_it_shouts(working: Recorders) -> None:
    # El de antes también ha dejado de poder: lo que no se graba no existe, así que tiene que verse.
    old = working.base / COMMIT / "cayi-recorder"
    old.write_text(old.read_text().replace("mode=good", "mode=silent"))
    working.build("silent")
    code, said = working.install(NEXT)
    assert code == 1 and "NOT fully back" in said and "IT IS NOT RECORDING" in said


def test_a_mark_that_was_starting_again_is_not_left_stopped(working: Recorders) -> None:
    before = working.installed()
    working.build("silent")
    code, said = working.install(NEXT, FAKE_STATE="activating")
    assert code == 1 and "NOT fully" not in said, said
    assert working.installed() == before and before["mark runs"] == COMMIT


def test_a_rollback_leaves_the_probes_of_the_alarms(working: Recorders) -> None:
    theirs = working.root / "run/systemd/system/cayi-probe-1-2.service"
    theirs.write_text("x")
    (working.root / "run/cayi-jail.theirs").mkdir()
    assert working.install(NEXT, FAKE_JAIL="ignored")[0] == 1
    assert theirs.exists()
    assert [p.name for p in (working.root / "run").glob("cayi-jail.*")] == ["cayi-jail.theirs"]


JAILS = [
    ("ignored", "REACHES 10.255.255.254"),
    ("paths", "REACHES /dev/shm"),
    ("system", "its ProtectSystem= does not block it"),
    ("status", "systemd did not apply part of its jail"),
    ("exdev", "it would seal nothing"),
    ("credentials", "does not see its credential healthcheck-url-extras"),
    ("cut", "OUR BLOCK"),
    ("cut-short", "did not finish"),
    ("down:api.hyperliquid.xyz", "something outside is down"),
]


@pytest.mark.parametrize(("wrong", "found"), JAILS)
def test_a_jail_that_does_not_hold_stops_the_update_before_the_mark(
    working: Recorders, wrong: str, found: str
) -> None:
    before = working.installed()
    working.log.unlink()
    code, said = working.install(NEXT, FAKE_JAIL=wrong)
    assert code == 1 and found in said, said
    assert working.installed() == before
    assert not any("restart" in c for c in working.calls())
    assert not list((working.root / "run/systemd/system").iterdir())


def test_healthchecks_down_installs_and_status_says_so_until_it_is_checked(host: Recorders) -> None:
    code, said = host.install(FAKE_JAIL="down:hc-ping.com")
    assert code == 0 and "installing anyway" in said, said
    code, said = host.admin("status", FAKE_EUID="1000")
    assert code == 3 and "NOT CHECKED YET: that cayi-mark.service reaches hc-ping.com" in said
    assert "ok: recording" in said and "deploy-alarms" not in said
    assert host.admin("check")[0] == 0
    assert host.admin("status", FAKE_EUID="1000")[0] == 0


def test_the_alarms_being_there_or_not_changes_nothing(host: Recorders) -> None:
    for name in ("etc/cayi-alarms", "etc/cayi-notify", "var/lib/cayi-alarms", "opt/cayi-alarms"):
        (host.root / name).mkdir(parents=True)
        (host.root / name / "theirs").write_text("x")
    code, said = host.install()
    # Y con ellas, se comprueba además que no leen lo suyo.
    assert code == 0 and f"{host.root}/etc/cayi-notify" in said, said
    assert host.uninstall()[0] == 0
    for name in ("etc/cayi-alarms", "etc/cayi-notify", "var/lib/cayi-alarms", "opt/cayi-alarms"):
        assert (host.root / name / "theirs").read_text() == "x"


def test_it_refuses_the_server_of_the_python_recorders(host: Recorders) -> None:
    (host.root / "opt/hl-recorder").mkdir()
    code, said = host.install()
    assert code == 1 and "the old recorders, in Python" in said
    assert not host.state.exists() and not host.base.exists()


@pytest.mark.parametrize("unit", ["hl-recorder.service", "hl-mark-recorder.service", ""])
def test_uninstall_does_not_touch_the_server_of_the_python_recorders(
    host: Recorders, unit: str
) -> None:
    # La carpeta es la misma, y pasarla a root pararía al mark que está grabando.
    if unit:
        (host.root / "etc/systemd/system" / unit).write_text("x")
    else:
        (host.root / "opt/hl-recorder").mkdir()
    (host.state / "marks-tmp").mkdir(parents=True)
    code, said = host.uninstall()
    assert code == 1 and "the old recorders, in Python" in said and "Nothing changed" in said
    assert host.chowned() == [] and host.calls() == []


def test_uninstall_does_nothing_where_there_is_nothing(host: Recorders) -> None:
    host.state.mkdir(parents=True)
    code, said = host.uninstall()
    assert code == 1 and "these recorders are not on this server" in said
    assert host.chowned() == [] and host.calls() == []


def test_it_checks_the_binary_and_the_dns_before_touching_anything(host: Recorders) -> None:
    (host.root / "etc/resolv.conf").write_text("nameserver 10.0.0.2\n")
    code, said = host.install()
    assert code == 1 and "the DNS of this server (10.0.0.2, in " in said
    (host.root / "etc/resolv.conf").write_text("nameserver 127.0.0.53\n")
    (host.sent / "build/cayi-recorder").write_text("another")
    code, said = host.install()
    assert code == 1 and "not the one the PC built" in said
    assert not host.state.exists() and not host.base.exists()


@pytest.mark.parametrize("folder", ["", *OWNERS])
def test_a_link_in_place_of_a_folder_is_refused(
    host: Recorders, tmp_path: Path, folder: str
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    planted = host.state / folder
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.symlink_to(outside)
    code, said = host.install()
    assert code == 1 and "is not a folder" in said
    assert not list(outside.iterdir()) and str(outside) not in str(host.chowned())


# --- Los checks y cómo va --------------------------------------------------------------------


@pytest.mark.parametrize("check", ["candles", "extras", "mark"])
def test_each_url_goes_to_its_own_file_and_is_never_shown(working: Recorders, check: str) -> None:
    urls = {p.name: p.read_text() for p in working.etc.iterdir()}
    code, said = working.admin("healthcheck", check, stdin=f"{URL}\n")
    assert code == 0, said
    assert URL not in said and "0123-abcd" not in "\n".join(working.calls())
    urls[f"{check}-healthcheck-url"] = f"{URL}\n"
    assert {p.name: p.read_text() for p in working.etc.iterdir()} == urls
    assert (working.etc / f"{check}-healthcheck-url").stat().st_mode & 0o777 == 0o600


def test_the_two_checks_of_the_candles_can_be_set_in_any_order(working: Recorders) -> None:
    code, said = working.admin("healthcheck", "extras", stdin=f"{URL}\n")
    assert code == 0 and "WARNING: the candles have no URL yet" in said, said
    code, said = working.admin("healthcheck", "candles", stdin=f"{URL}-c\n")
    assert code == 0 and "WARNING" not in said, said
    code, said = working.admin("healthcheck", "extras", stdin=f"{URL}\n")
    assert code == 0 and "WARNING" not in said, said


@pytest.mark.parametrize("url", ["", "https://evil.example/a", f"{URL}?x=1", f'{URL}"'])
def test_a_url_that_is_not_of_a_check_changes_nothing(working: Recorders, url: str) -> None:
    code, said = working.admin("healthcheck", "mark", stdin=f"{url}\n")
    assert code == 1 and "nothing changed" in said
    assert (working.etc / "mark-healthcheck-url").read_text() == ""


@pytest.mark.parametrize("check", ["candles", "extras"])
def test_a_ping_that_healthchecks_does_not_take_is_said(working: Recorders, check: str) -> None:
    code, said = working.admin("healthcheck", check, stdin=f"{URL}\n",
                               FAKE_PING="ping failed: HTTP 404")  # fmt: skip
    assert code == 1 and "its check got no good ping" in said


def test_the_url_of_another_check_is_refused(working: Recorders) -> None:
    assert working.admin("healthcheck", "candles", stdin=f"{URL}\n")[0] == 0
    for check in ("mark", "extras"):
        code, said = working.admin("healthcheck", check, stdin=f"{URL}\n")
        assert code == 1 and "candles-healthcheck-url: each check has its own" in said
        assert URL not in said and (working.etc / f"{check}-healthcheck-url").read_text() == ""
    assert working.admin("healthcheck", "candles", stdin=f"{URL}\n")[0] == 0  # la suya, otra vez


def test_an_hour_that_is_not_sealed_is_not_recording_all(working: Recorders) -> None:
    [current] = (working.state / "marks-tmp").iterdir()
    left = current.with_name("20261227T090000.000Z.7.jsonl")
    left.write_text(current.read_text())
    code, said = working.admin("status", FAKE_EUID="1000")
    assert (
        code == 1 and f"NOT RECORDING ALL: the mark: the hour of {left.name} is not sealed" in said
    )


def test_status_looks_at_what_is_recorded_not_at_the_units(working: Recorders) -> None:
    code, said = working.admin("status", FAKE_EUID="1000")
    assert code == 0 and "ok: recording" in said, said
    [current] = (working.state / "marks-tmp").iterdir()
    current.write_text(re.sub(r'"t":\d{13}', '"t":1700000000000', current.read_text()))
    for path in (working.state / "candles/5m").iterdir():
        path.rename(path.with_name("20261201T000000Z.json.gz"))
    code, said = working.admin("status", FAKE_EUID="1000")
    assert code == 1 and "ok: recording" not in said
    assert "NOT RECORDING ALL: the mark: no price in" in said
    assert "NOT RECORDING ALL: candles/5m: nothing new in" in said
    assert working.admin("status")[0] == 1  # como root no: leería dentro de sus carpetas


def test_what_the_recorder_wrote_is_never_evaluated(working: Recorders) -> None:
    [current] = (working.state / "marks-tmp").iterdir()
    current.write_text('{"t":a[$(touch pwned)],"mark":"1"}\n')
    code, said = working.admin("status", FAKE_EUID="1000")
    assert code == 1 and "no price in this hour's file" in said
    assert not Path("pwned").exists()


# --- Desinstalar -----------------------------------------------------------------------------


def test_uninstall_keeps_every_thing_recorded_and_a_reinstall_goes_on(working: Recorders) -> None:
    before, lines = working.recorded(), working.mark_lines()
    code, said = working.uninstall()
    assert code == 0, said
    assert working.installed() == {"current": "none", "checked": "nothing", "enabled": "",
                                   "active": "", "mark runs": ""}  # fmt: skip
    assert (working.root / "users").read_text() == "ops\n"
    assert before.items() <= working.recorded().items()
    assert not list((working.state / "marks-tmp").iterdir())  # la hora en curso, sellada
    assert working.mark_lines()[: len(lines)] == lines
    assert {working.owner(p) for p in working.state.rglob("*")} == {"root:root"}
    recorded = working.recorded()
    code, said = working.install(NEXT)
    assert code == 0, said
    assert {d: working.owner(working.state / d) for d in OWNERS} == OWNERS
    assert recorded.items() <= working.recorded().items()


def test_uninstall_has_no_way_to_delete_what_was_recorded(working: Recorders) -> None:
    before = working.installed()
    code, said = working.uninstall("--purge")
    assert code == 2 and "never deleted" in said and working.installed() == before


def test_a_hard_link_stops_the_uninstall_and_leaves_it_recording(
    working: Recorders, tmp_path: Path
) -> None:
    secret = tmp_path / "secret"
    secret.write_text("x")
    os.link(secret, working.state / "marks/planted")
    code, said = working.uninstall()
    assert code == 1 and "more than one hard link" in said and "nothing removed" in said
    found = working.installed()
    assert found["mark runs"] == COMMIT and found["active"] == "cayi-candles.timer"
    assert str(working.state / "marks/planted") not in [str(p) for p in working.chowned()]


def test_uninstall_seals_what_a_dead_recorder_left(working: Recorders) -> None:
    (working.root / "mark.pid").write_text("0\n")  # murió, y systemd no llegó a relanzarlo
    assert list((working.state / "marks-tmp").iterdir())
    lines = working.mark_lines()
    code, said = working.uninstall()
    assert code == 0 and "NOT sealed" not in said, said
    assert not list((working.state / "marks-tmp").iterdir()) and working.mark_lines() == lines


def test_uninstall_stops_if_systemd_does_not_stop_the_mark(working: Recorders) -> None:
    before = working.installed()
    order = "disable --now cayi-candles.timer cayi-mark.service"
    code, said = working.uninstall(FAKE_FAIL=order)
    assert code == 1 and "systemd did not stop cayi-mark.service" in said, said
    assert working.installed() == before
    assert working.owner(working.state / "marks") == OWNERS["marks"]


def test_uninstall_says_which_hours_it_could_not_seal(working: Recorders) -> None:
    old = working.base / COMMIT / "cayi-recorder"
    old.write_text(old.read_text().replace("mode=good", "mode=unsealed"))
    code, said = working.uninstall()
    assert code == 0 and "hours of the mark NOT sealed" in said, said
    assert list((working.state / "marks-tmp").iterdir())


# --- Desde el PC -----------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Un repo de juguete, con lo que manda deploy-recorders.sh en su origin/main."""
    script = checkout(tmp_path / "repo", "deploy-recorders.sh", "north-root", "north")
    folder = script.parents[1]
    for name in [*sent_files(), "src/cayiforge/data/servers.py"]:
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / name, folder / name)
    git = ["git", "-C", str(folder), "-c", "user.name=x", "-c", "user.email=x@example.com"]
    for order in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"],
                  ["update-ref", "refs/remotes/origin/main", "HEAD"]):  # fmt: skip
        subprocess.run([*git, *order], env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"},
                       check=True)  # fmt: skip
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # ssh apunta la orden y guarda lo que le llega; nix "construye" un binario.
    for name, body in {
        "ssh": f'printf "%s\\n" "$*" >> {tmp_path}/ssh.log; cat > {tmp_path}/stdin',
        "nix": f"cd {tmp_path}; mkdir -p out/bin; echo bin > out/bin/cayi-recorder; echo $PWD/out",
    }.items():
        (bin_dir / name).write_text(f"#!{shutil.which('bash')}\n{body}\n")
        (bin_dir / name).chmod(0o755)
    return script


def deploy(script: Path, *args: str, typed: str = "") -> tuple[int, str, str]:
    """Lanza deploy-recorders.sh; devuelve su código, lo que dijo y las órdenes de ssh."""
    folder = script.parents[2]
    done = subprocess.run(
        ["bash", str(script), "--host", "north-root", *args], input=typed, text=True,
        capture_output=True, check=False,
        env={**os.environ, "PATH": f"{folder}/bin:{os.environ['PATH']}"},
    )  # fmt: skip
    log = folder / "ssh.log"
    return done.returncode, done.stdout + done.stderr, log.read_text() if log.exists() else ""


def test_install_sends_only_what_it_needs_and_everything_of_root(repo: Path) -> None:
    code, said, ssh = deploy(repo, "install", typed="y\n")
    assert code == 0, said
    assert len(ssh.splitlines()) == 1 and "north-root" in ssh  # un toque
    assert "server/cayi-recorder/install.sh" in ssh and "--no-same-owner" in ssh
    listed = subprocess.run(["tar", "-tvf", str(repo.parents[2] / "stdin")], text=True,
                            capture_output=True, check=True).stdout.splitlines()  # fmt: skip
    names = {line.split()[-1].removeprefix("./") for line in listed if not line.startswith("d")}
    assert names == {*sent_files(), "build/cayi-recorder", "build/cayi-recorder.sha256"}
    assert all(" root/root " in line for line in listed)


def test_install_says_the_day_from_which_the_pc_believes_north(repo: Path) -> None:
    code, said, _ = deploy(repo, "install", typed="n\n")
    assert code == 1 and f"records since {NORTH.since:%Y-%m-%d} (NORTH.since" in said
    old = NORTH.since < pd.Timestamp.now(tz="UTC").normalize() - pd.Timedelta("1D")
    assert ("IF THIS IS THE FIRST INSTALL, answer N" in said) == old


@pytest.mark.parametrize("order", [("install",), ("uninstall",)])
def test_without_a_yes_nothing_is_sent(repo: Path, order: tuple[str, ...]) -> None:
    code, said, ssh = deploy(repo, *order, typed="n\n")
    assert code == 1 and "nothing changed" in said and ssh == ""


def test_the_url_travels_only_on_stdin(repo: Path) -> None:
    code, said, ssh = deploy(repo, "healthcheck", "extras", typed=f"{URL}\ny\n")
    assert code == 0 and "0123-abcd" not in ssh + said
    assert (repo.parents[2] / "stdin").read_text() == f"{URL}\n"
    code, said, _ = deploy(repo, "healthcheck", "extras", typed="https://evil.example/a\ny\n")
    assert code == 2 and "nothing changed" in said


def test_status_enters_as_ops(repo: Path) -> None:
    code, _, ssh = deploy(repo, "status")
    assert code == 0 and re.search(r" north bash /opt/cayi-recorder/current/admin\.sh status$", ssh)


@pytest.mark.parametrize(
    "args", [(), ("purge",), ("uninstall", "--purge"), ("healthcheck",), ("healthcheck", "x")]
)
def test_an_unknown_order_does_not_connect(repo: Path, args: tuple[str, ...]) -> None:
    code, said, ssh = deploy(repo, *args)
    assert code == 2 and "usage:" in said and ssh == ""
