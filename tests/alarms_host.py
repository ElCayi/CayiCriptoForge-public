"""Un servidor de juguete para ejecutar enteros los scripts de root de las alarmas, sin root.

Copia server/cayi-alarms con las rutas del sistema (`/opt`, `/var/lib`, `/etc`…) cambiadas por
una carpeta temporal, y pone delante en el PATH órdenes falsas de lo que pide root o systemd
(`runuser`, `chown`, `systemctl`…): apuntan qué se les pide y llevan la cuenta de los dueños. Lo
demás (find, rm, mv, ln…) es de verdad. Cada script corre con `set -x` en un archivo aparte: así
se ve qué rutas tocó root él mismo y cuáles por `runuser` (`Host.inside`).

Lo que no prueba: los permisos de verdad, los montajes de las unidades y la red. Eso se
comprueba en el servidor (server/cayi-alarms/jails.sh).
"""

import getpass
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "c0" * 20
LIVE, FETCH, NOTIFY = "cayi-alarms", "cayi-alarms-fetch", "cayi-notify"
WHEEL = "cayiforge-0.1.0-py3-none-any.whl"
# Dónde está cada servicio en la carpeta de estado, con su dueño: ahí root no entra.
SERVICE_DIRS = {
    "live": f"{LIVE}:{LIVE}",
    "seen": f"{FETCH}:{LIVE}",
    "state": f"{NOTIFY}:{NOTIFY}",
    "outbox/alarms": f"{LIVE}:{LIVE}",
}
SYSTEM = re.compile(r"(?<![\w}/.$])/(?=(?:opt|etc|run|root|var/lib|proc/sys)\b)")

# Las órdenes falsas. $H es la raíz del servidor de juguete; $LOG, donde se apunta cada llamada.
STUBS = {
    "runuser": """
[[ $1 == -u && $3 == -- ]] || exit 99
printf 'runuser %s: %s\\n' "$2" "${*:4}" >> "$LOG"
user=$2; shift 3
# Las credenciales, de root 0600: a un usuario de las alarmas no se le dejan leer.
if [[ ${FAKE_FAIL:-} == runuser && $1 == test ]]; then exit 1; fi
if [[ $1 == test && $2 == -r && ($3 == "$H"/etc/cayi-* || $3 == "$H"/run/credentials/*) ]]; then
  exit 1
fi
# Ni a ops lo del repartidor.
if [[ $user == ops && $1 == test && $3 == "$H"/var/lib/cayi-alarms/state ]]; then
  [[ ${FAKE_JAIL:-} == ops ]] || exit 1
fi
# La sonda sin jaula: aquí no sale a la red, contesta el servidor de juguete.
if [[ $1 == */jail-probe.sh ]]; then exec "$REAL_PYTHON" "$FAKE_JAIL_PY" - "${@:2}"; fi
AS_USER=$user exec "$@"
""",
    "chown": """
[[ $1 == -h ]] || { echo "chown without -h: $*" >&2; exit 99; }
owner=$2; shift 2
for p; do printf '%s\\t%s\\n' "$p" "$owner" >> "$H/owners"; done
""",
    "install": """
owner=root group=root dir=0 args=()
while (($#)); do
  case $1 in
    -o) owner=$2; shift 2 ;;
    -g) group=$2; shift 2 ;;
    -d) dir=1; args+=("$1"); shift ;;
    *) args+=("$1"); shift ;;
  esac
done
"$REAL_INSTALL" "${args[@]}" || exit
if ((dir)) && [[ $owner:$group != root:root ]]; then
  printf '%s\\t%s\\n' "${args[-1]}" "$owner:$group" >> "$H/owners"
fi
""",
    "stat": """
if [[ $1 == -c && ($2 == %U || $2 == %U:%G) ]]; then
  who=$(awk -F '\\t' -v p="$3" '$1 == p {o = $2} END {print o ? o : "root:root"}' "$H/owners")
  if [[ $2 == %U ]]; then who=${who%%:*}; fi
  echo "$who"
  exit
fi
exec "$REAL_STAT" "$@"
""",
    "chgrp": "exit 0",
    "useradd": 'echo "${@: -1}" >> "$H/users"',
    "groupadd": 'echo "${@: -1}" >> "$H/groups"',
    "usermod": 'echo "usermod $*" >> "$LOG"',
    "userdel": 'sed -i "/^$1\\$/d" "$H/users"; sed -i "/^$1\\$/d" "$H/groups"',
    "groupdel": 'sed -i "/^$1\\$/d" "$H/groups"',
    "getent": '[[ $1 == group ]] && grep -qx "$2" "$H/groups"',
    "id": '[[ $1 == -u && -n ${2:-} ]] || exec "$REAL_ID" "$@"; grep -qx "$2" "$H/users"',
    "systemd-analyze": """
echo "systemd-analyze $*" >> "$LOG"
if [[ ${FAKE_FAIL:-} == systemd-analyze ]]; then
  echo "systemd-analyze: unrecognized option '--recursive-errors=no'" >&2; exit 1
fi
""",
    "sleep": "exit 0",
    "free": "echo Mem:",
    "systemctl": """
echo "systemctl $*" >> "$LOG"
if [[ -n ${FAKE_FAIL:-} && $* == "$FAKE_FAIL"* ]]; then exit 1; fi
state=$H/var/lib/cayi-alarms
case "$*" in
  "show -p ActiveState"*) printf 'inactive\\ninactive\\n' ;;
  "show -p MainPID"*) echo 0 ;;
  "cat cayi-"*) cat "$H/etc/systemd/system/$2" ;;
  "start cayi-probe-"*)
    "$REAL_PYTHON" "$FAKE_JAIL_PY" "$H/run/systemd/system/$2" > "$H/journal-$2" ;;
  "show -p MemoryHigh"*) echo "${FAKE_HIGH:-805306368}" ;;
  "show -p MemoryMax"*) echo 1073741824 ;;
  "show -p NRestarts"*) echo 0 ;;
  "restart cayi-notify.service")
    mkdir -p "$H/run/credentials/cayi-notify.service"
    [[ ${FAKE_CREDENTIALS:-} == elsewhere ]] \
      || touch "$H/run/credentials/cayi-notify.service/telegram-token" ;;
  "is-enabled "*) [[ -e $H/enabled/$2 ]] || { echo disabled; exit 1; }; echo enabled ;;
  "is-active "*) [[ -e $H/enabled/${*: -1} ]] || { echo inactive; exit 3; }; echo active ;;
  enable*) shift; for u; do [[ $u == --now ]] || touch "$H/enabled/$u"; done ;;
  disable*) shift; for u; do rm -f "$H/enabled/$u"; done ;;
  "start cayi-alarms.service")
    now=$(date +%s) line=
    case ${FAKE_CYCLE:-good} in
      good) line="$now success exited 0 104857600 0 $now" ;;
      blind) line="$now exit-code exited 3 104857600 0 $now" ;;
      sys) line="$now core-dump dumped SYS 104857600 0 $now" ;;
      socket) line="$now exit-code exited 1 104857600 0 $now" ;;
      symlink) ln -sfn "$FAKE_SECRET" "$state/live/last-cycle" ;;
    esac
    # Como record-cycle.sh: un temporal y un rename, que sustituye lo que hubiera.
    if [[ -n $line ]]; then
      echo "$line" > "$state/live/.new"
      mv -f "$state/live/.new" "$state/live/last-cycle"
    fi ;;
esac
""",
    "journalctl": """
echo "journalctl $*" >> "$LOG"
case "$*" in
  "-u cayi-probe-"*) cat "$H/journal-$2" ;;
  "-u cayi-notify.service --since"*)
    echo "cayi-notify: credentials: telegram-token (present)"
    echo "cayi-notify: first cycle done"
    # Lo que diría el canal de correo, si hay cuenta: que entra, o lo que diga FAKE_EMAIL.
    if [[ -s $H/etc/cayi-notify/email ]]; then
      echo "cayi-notify: email: on for alarms"
      # Con FAKE_QUIET, ya lo dijo hace días y no lo repite.
      [[ -n ${FAKE_QUIET:-} ]] \\
        || echo "cayi-notify: email: ${FAKE_EMAIL:-the server takes the login}"
    fi
    # Y lo que haría con los sobres de prueba, por los dos canales.
    for f in "$H"/var/lib/cayi-alarms/outbox/alarms/test*.json; do
      [[ -e $f ]] || continue
      id=$(basename "$f" .json)
      echo "cayi-notify: alarms/$id: sent (quiet)"
      if [[ -s $H/etc/cayi-notify/email && -z ${FAKE_EMAIL:-} ]]; then
        echo "cayi-notify: email: alarms/$id: sent"
      fi
    done ;;
  "-u cayi-notify.service -n 1 "*--grep*)
    said="cayi-notify: email: ${FAKE_EMAIL:-on for alarms}"
    echo "2026-12-20T03:00:00+0000 north cayi-notify[7]: $said" ;;
  *cayi-alarms.service*)
    [[ ${FAKE_CYCLE:-} != socket ]] \
      || echo "OSError: [Errno 97] Address family not supported by protocol" ;;&
  *cayi-alarms-fetch.service*) echo "fetch: done in 1 s; credentials: healthcheck-url (empty)" ;;
esac
""",
    # El de Debian: hace un venv de mentira (sin red) y lo demás lo pasa al de verdad.
    "python3": """
case "$*" in
  *"-m venv "*)
    mkdir -p "${@: -1}/bin" "${@: -1}/lib/python3.13/site-packages"
    printf '#!%s\\nexit 0\\n' "$BASH" > "${@: -1}/bin/python"
    chmod +x "${@: -1}/bin/python" ;;
  *"import ensurepip, venv"*) ;;
  *) exec "$REAL_PYTHON" "$@" ;;
esac
""",
}

# Lo que contestaría jail-probe.sh en la copia de una unidad, según lo que ponga la copia: así se
# comprueba también que jails.sh quita en cada variante lo que dice. FAKE_JAIL lo estropea.
FAKE_JAIL_PY = """
import os, re, sys

unit = "" if sys.argv[1] == "-" else open(sys.argv[1]).read()
wrong = os.environ.get("FAKE_JAIL", "").split()
state = os.environ["H"] + "/var/lib/cayi-alarms"
last = re.findall(r"^ExecStart=(.*)$", unit, re.M)
tests = last[-1].split()[1:] if unit else sys.argv[2:]
user = (re.findall(r"^User=(.*)$", unit, re.M) or ["plain"])[0]
listed = "IPAddressDeny=" in unit
offline = "PrivateNetwork=yes" in unit
no_sockets = "\\nRestrictAddressFamilies=none\\n" in unit
hidden = " ".join(re.findall(r"^InaccessiblePaths=(.*)$", unit, re.M)).split()
hidden = [path.lstrip("-") for path in hidden] if "paths" not in wrong else []
own = {
    "cayi-alarms": (["seen", "outbox/alarms", "live"], ["live", "outbox/alarms"]),
    "cayi-alarms-fetch": (["seen", "live"], ["seen"]),
    "cayi-notify": (["state", "outbox/alarms", "live", "seen"], ["state"]),
    "plain": ([], []),
}[user]
reads, writes = ([f"{state}/{d}" for d in dirs] for dirs in own)


def tried(host):
    with open(os.environ["H"] + "/tried-" + host, "a+") as f:
        f.write("x")
        f.seek(0)
        return len(f.read())


def answer(what, value):
    if "broken" in wrong and what == "udp":
        return "other"
    if what in ("udp", "https", "smtp"):
        if no_sockets and "socket" not in wrong:
            return "no-socket" if what == "udp" else "no-dns"
        if offline and "network" not in wrong:
            return "unreachable" if what == "udp" else "no-dns"
    if what == "syscall":
        return "killed" if "~io_uring_setup" in unit and "io_uring" not in wrong else "allowed"
    if what == "unix":
        if no_sockets and "unix" not in wrong:
            return "no-socket"
        if os.path.dirname(value) in hidden:
            return "refused"
        return "connected"
    if what == "udp" and f"noway:{value}" in wrong:  # una ruta blackhole del proveedor
        return "other"
    if what == "udp" and f"lost:{value}" in wrong and listed:  # sin salida, pero solo en la jaula
        return "unreachable"
    if what == "udp":
        return "blocked" if listed and "ignored" not in wrong else "sent"
    if what in ("https", "smtp"):
        if f"no-name:{value}" in wrong:  # un nombre que no existe, ni dentro ni fuera
            return "no-dns"
        if "no-dns" in wrong or ("dns" in wrong and listed):
            return "no-dns"
        if f"mute:{value}" in wrong and not unit:  # el control no llega a contestar
            return "?"
        # `down:<host>`, caído también sin la jaula; `down<n>:<host>`, solo las n primeras veces.
        for word in wrong:
            found = re.fullmatch(r"down([0-9]*):(.*)", word)
            if found and found[2] == value and tried(value) <= int(found[1] or 1000):
                return "no-answer(curl:28)"
        if ("cut" in wrong and listed) or ("jail" in wrong and unit):
            return "no-answer(curl:7)"
        return "reached"
    if what == "status":
        return "nnp=1,capbnd=0,seccomp=2" if "status" not in wrong else "nnp=0,capbnd=0,seccomp=2"
    if value == "/dev/shm" or (what == "read" and value in hidden):
        return "refused" if value in hidden else {"read": "read", "write": "wrote"}[what]
    if "/cayi-jail." in value:  # la carpeta de todos: la cierra ProtectSystem=, no los permisos
        return "read-only" if "\\nProtectSystem=" in unit and "system" not in wrong else "wrote"
    if what == "link":
        return "exdev" if "exdev" in wrong else "linked"
    if f"{what}:{value}" in wrong:
        return {"read": "read", "write": "wrote"}[what]
    if value in (reads if what == "read" else writes) and f"no-{what}" not in wrong:
        return {"read": "read", "write": "wrote"}[what]
    return "refused"


for test in tests:
    print("probe", test, answer(*test.split(":", 1)))
if "cut-short" not in wrong and not ("cut-once" in wrong and tried("cut") == 1):
    print("probe done")
"""


def checkout(folder: Path, script: str, *aliases: str) -> Path:
    """Crea un repo de juguete para lanzar un script de despliegue; devuelve dónde está el script.

    Con `script` y project-ssh.sh de verdad, y un ssh/ que ya tiene la IP y la huella (inventadas)
    de cada servidor de `aliases`: en el del repo pueden faltar todavía.
    """
    (folder / "scripts").mkdir(parents=True, exist_ok=True)
    (folder / "ssh").mkdir()
    for name in (script, "project-ssh.sh"):
        (folder / "scripts" / name).write_text((ROOT / "scripts" / name).read_text())
    blocks = [f"Host {a}\n  HostName 192.0.2.7\n  HostKeyAlias key-{a}\n" for a in aliases]
    (folder / "ssh/config").write_text("".join(blocks))
    keys = [f"key-{a} ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA+/x=\n" for a in aliases]
    (folder / "ssh/known_hosts").write_text("".join(keys))
    return folder / "scripts" / script


class Host:
    """El servidor de juguete: su raíz, sus órdenes falsas y lo que manda deploy-alarms.sh."""

    def __init__(self, folder: Path) -> None:
        """Crea la raíz, las órdenes falsas y lo que llegaría en el tar (`sent`)."""
        self.root = folder / "host"
        self.state = self.root / "var/lib/cayi-alarms"
        self.base = self.root / "opt/cayi-alarms"
        self.sent = folder / "sent"
        self.bin = folder / "bin"
        self.log = folder / "calls.log"
        self.trace = folder / "trace"
        for name in ("opt", "root", "etc/systemd/system", "var/lib/systemd/timers",
                     "run/systemd/system", "enabled"):  # fmt: skip
            (self.root / name).mkdir(parents=True)
        (self.root / "proc/sys/fs").mkdir(parents=True)
        for knob in ("protected_hardlinks", "protected_symlinks"):
            (self.root / "proc/sys/fs" / knob).write_text("1\n")
        for name in ("systemd/journal/stdout", "dbus/system_bus_socket",
                     "systemd/resolve/io.systemd.Resolve"):  # fmt: skip
            (self.root / "run" / name).parent.mkdir(parents=True, exist_ok=True)
            os.mknod(self.root / "run" / name, stat.S_IFSOCK | 0o666)
        for name in ("owners", "users", "groups"):
            (self.root / name).write_text("")
        (self.root / "users").write_text("ops\n")  # de la puesta a punto del servidor
        (self.root / "etc/passwd").write_text("")
        (self.root / "etc/resolv.conf").write_text("nameserver 127.0.0.53\n")
        self.bin.mkdir()
        (folder / "fake_jail.py").write_text(FAKE_JAIL_PY)
        self.fake_jail = folder / "fake_jail.py"
        bash = shutil.which("bash")
        for name, body in STUBS.items():
            (self.bin / name).write_text(f"#!{bash}\n{body}\n")
            (self.bin / name).chmod(0o755)
        self._send()

    def _send(self) -> None:
        """Deja en `sent` lo de un commit, con las rutas cambiadas, y lo que construye el PC."""
        for folder in ("server/cayi-alarms", "server/cayi-notify/scripts"):
            (self.sent / folder).mkdir(parents=True)
            for path in sorted((ROOT / folder).iterdir()):
                target = self.sent / folder / path.name
                target.write_text(self.rewrite(path.read_text(), path.name))
                target.chmod(path.stat().st_mode & 0o777)
        (self.sent / "configs/alarms").mkdir(parents=True)
        (self.sent / "configs/alarms/live.toml").write_text("# none\n")
        build = self.sent / "build"
        build.mkdir()
        (build / "requirements.txt").write_text("# none\n")
        (build / "manifest.txt").write_text("cayiforge==0.1.0\n")
        (build / WHEEL).write_bytes(b"wheel")
        (build / "cayi-notify").write_text(f"#!{shutil.which('bash')}\nexit 0\n")
        (build / "cayi-notify").chmod(0o755)
        for name, sums in ((WHEEL, "cayiforge.sha256"), ("cayi-notify", "cayi-notify.sha256")):
            sha = hashlib.sha256((build / name).read_bytes()).hexdigest()
            (build / sums).write_text(f"{sha}  {name}\n")

    def rewrite(self, text: str, name: str) -> str:
        """Cambia las rutas del sistema por las de aquí y, en los de root, lo que exige ser root."""
        text = text.replace("/usr/bin/python3", str(self.bin / "python3"))
        text = SYSTEM.sub(f"{self.root}/", text)
        text = text.replace("$EUID", "${FAKE_EUID:-0}")
        if name in ("install.sh", "admin.sh", "uninstall.sh"):
            assert "FAKE_EUID" in text, name
            text = text.replace("-user root", f"-user {getpass.getuser()}")
            first, rest = text.split("\n", 1)
            text = f"{first}\nexec 9>> '{self.trace}'; BASH_XTRACEFD=9; set -x\n{rest}"
        return text

    def run(self, script: Path, *args: str, stdin: str = "", **env: str) -> tuple[int, str]:
        """Ejecuta un script de root; devuelve su código y todo lo que dijo.

        Con CUT="1", la conexión está cortada: nadie lee lo que escribe.
        """
        cut = env.pop("CUT", "") == "1"
        reader, writer = os.pipe()
        os.close(reader)
        real = {f"REAL_{n.upper()}": str(shutil.which(n)) for n in ("install", "stat", "id")}
        result = subprocess.run(
            ["bash", str(script), *args],
            env={**os.environ, **real, "REAL_PYTHON": sys.executable, "H": str(self.root),
                 "LOG": str(self.log), "FAKE_JAIL_PY": str(self.fake_jail),
                 "PATH": f"{self.bin}:{os.environ['PATH']}", **env},
            input=stdin, text=True, check=False, timeout=120,
            stdout=writer if cut else subprocess.PIPE, stderr=writer if cut else subprocess.PIPE,
        )  # fmt: skip
        os.close(writer)
        return result.returncode, "" if cut else result.stdout + result.stderr

    def install(self, commit: str = COMMIT, **env: str) -> tuple[int, str]:
        """Ejecuta install.sh con lo de `sent`."""
        script = self.sent / "server/cayi-alarms/install.sh"
        return self.run(script, commit, str(self.sent), **env)

    def change(self) -> None:
        """Cambia un poco cada unidad de `sent`: lo que llegaría con otro commit."""
        for unit in (self.sent / "server/cayi-alarms").glob("cayi-*"):
            unit.write_text(unit.read_text() + "# another commit\n")

    def installed(self) -> dict[str, str]:
        """Lo que una vuelta atrás devuelve: unidades, `current`, lo activado y lo comprobado."""
        units = self.root / "etc/systemd/system"
        found = {p.name: p.read_text() for p in units.iterdir()}
        for link in (self.base / "current", self.base / "configs/current"):
            found[str(link)] = os.readlink(link) if link.is_symlink() else "none"
        record = self.base / "jails-checked"
        found["checked"] = record.read_text() if record.exists() else "nothing"
        found["enabled"] = " ".join(sorted(p.name for p in (self.root / "enabled").iterdir()))
        return found

    def admin(self, *args: str, stdin: str = "", **env: str) -> tuple[int, str]:
        """Ejecuta el admin.sh instalado."""
        return self.run(self.base / "current/admin.sh", *args, stdin=stdin, **env)

    def uninstall(self, *args: str, **env: str) -> tuple[int, str]:
        """Ejecuta el uninstall.sh del commit, como deploy-alarms.sh."""
        return self.run(self.sent / "server/cayi-alarms/uninstall.sh", *args, **env)

    def owner(self, path: Path) -> str:
        """Dice el último dueño que se le dio a `path` (`usuario:grupo`); root si a nadie más."""
        found = "root:root"
        for line in (self.root / "owners").read_text().splitlines():
            name, who = line.split("\t")
            if name == str(path):
                found = who
        return found

    def chowned(self) -> list[Path]:
        """Las rutas a las que root cambió el dueño, tal como se las dio a chown."""
        lines = (self.root / "owners").read_text().splitlines()
        return [Path(line.split("\t")[0]) for line in lines]

    def calls(self) -> list[str]:
        """Lo que se pidió a las órdenes falsas, en orden."""
        return self.log.read_text().splitlines() if self.log.exists() else []

    def inside(self) -> list[str]:
        """Las órdenes que root dio él mismo con una ruta de dentro de la carpeta de un servicio.

        Las que van por `runuser` no cuentan: esas corren como su dueño. Nombrar la carpeta en sí
        tampoco: su entrada está en una de root. Ni el nombre de una prueba de jail-probe.sh
        (`link:<ruta>:<ruta>`), que root solo escribe en la unidad de la sonda.
        """
        inner = re.compile(rf"(?<!:){re.escape(str(self.state))}/(live|seen|state|outbox/alarms)/")
        orders = re.split(r"\n(?=\++ )", self.trace.read_text() if self.trace.exists() else "")
        return [o for o in orders if inner.search(o) and not re.match(r"\++ (as_user|runuser) ", o)]
