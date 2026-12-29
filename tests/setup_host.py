"""Un servidor Debian 13 de juguete para ejecutar entero server/host/setup.sh, sin root ni systemd.

Como alarms_host.py: copia server/host con las rutas del sistema cambiadas por una carpeta temporal
y pone delante en el PATH órdenes falsas de lo que pide root, systemd, apt o red. ssh-keygen, sed,
cmp, mv… son de verdad. El `sshd` falso lee los archivos de juguete como el de Debian 13 (el primer
valor manda); sus respuestas se compararon con las del paquete real. Lo que no prueba: sshd, apt y
systemd de verdad.

`FAKE_FAIL` hace que no conteste toda orden que empiece así; `FAKE_KILL` mata al script justo
antes de que esa orden haga nada, como si el servidor se apagara ahí; tras `FAKE_UNDO_AFTER`, la
vuelta atrás corre entera, como si le hubiera llegado la hora. Con `FAKE_HANG`, lo que corre como
otro usuario no acaba ni hace caso a TERM.
"""

import getpass
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARDENING = """PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
"""
ADDED = """AuthenticationMethods publickey
PubkeyAuthOptions touch-required
AuthorizedKeysFile .ssh/authorized_keys
X11Forwarding no
"""
KEYS = {
    name: f"{kind} {body} {name}"
    for name, kind, body in (
        (
            "cayi-usb-key",
            "sk-ssh-ed25519@openssh.com",
            "AAAAGnNrLXNzaC1lZDI1NTE5QG9wZW5zc2guY29tAAAAIAEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEB"
            "AAAABHNzaDo=",
        ),
        (
            "other-key",
            "ssh-ed25519",
            "AAAAC3NzaC1lZDI1NTE5AAAAIAICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgIC",
        ),
    )
}
SYSTEM = re.compile(r"(?<![\w}/.$])/(?=(?:etc|run|var|proc)/)")

SSHD = r"""
import glob, os, sys
H = os.environ["H"]
values = {}
bad = False
def read(path):
    global bad
    for line in open(path):
        words = line.split(None, 1)
        if not words or words[0].startswith("#"):
            continue
        key, value = words[0].lower(), words[1].strip() if len(words) > 1 else ""
        if key == "include":
            for name in sorted(glob.glob(value)):
                read(name)
        elif key == "broken":
            bad = True
        else:
            values.setdefault(key, value)
read(H + "/etc/ssh/sshd_config")
if bad:
    sys.exit("sshd: Bad configuration option: Broken")
if "-T" in sys.argv:
    base = {"port": "22", "permitrootlogin": "without-password", "pubkeyauthentication": "yes",
            "passwordauthentication": "yes", "kbdinteractiveauthentication": "yes",
            "x11forwarding": "no", "authenticationmethods": "any", "pubkeyauthoptions": "none",
            "authorizedkeysfile": ".ssh/authorized_keys .ssh/authorized_keys2",
            "authorizedkeyscommand": "none", "trustedusercakeys": "none"}
    for key, value in {**base, **values}.items():
        print(key, value.replace("prohibit-password", "without-password"))
"""

# Todas pasan antes por `common`: se apuntan, y fallan o matan si se lo piden.
COMMON = """
name=${0##*/}
echo "$name $*" >> "$LOG"
if [[ -n ${FAKE_KILL:-} && "$name $*" == $FAKE_KILL* ]]; then kill -9 0; fi
if [[ -n ${FAKE_FAIL:-} && "$name $*" == $FAKE_FAIL* ]]; then echo "$name: no" >&2; exit 100; fi
# Tras la recarga, /etc pasa a ser de solo lectura: ni se deshace ni se vuelve a programar.
if [[ -n ${FAKE_BROKEN_ETC:-} && -f $H/etc-broken \
  && "$name $*" =~ ^systemctl\\ (reload-or-restart|daemon-reload) ]]; then exit 100; fi
undo=$H/var/lib/cayi-host/sshd-undo/undo.sh
if [[ -n ${FAKE_UNDO_AFTER:-} && "$name $*" == $FAKE_UNDO_AFTER* && -f $undo ]]; then
  trap 'bash "$undo" > /dev/null' EXIT
fi
"""
STUBS = {
    "sshd": '"$REAL_PYTHON" "$SSHD_PY" "$@"',
    "python3": '[[ $* == *"import ensurepip, venv"* ]] && grep -q "^python3-venv " "$H/dpkg"',
    "systemd-analyze": """
if [[ $1 == cat-config ]]; then
  cat "$H/etc/systemd/journald.conf" "$H"/etc/systemd/journald.conf.d/*.conf 2> /dev/null || true
  exit
fi
[[ $1 == calendar && $2 == *" Europe/Madrid" ]]
""",
    "sleep": "exit 0",
    "runuser": """
[[ $1 == -u && $3 == -- ]] || exit 99
if { : >&9; } 2> /dev/null; then touch "$H/lock-leaked"; fi
if [[ ${FAKE_HANG:-} == kept ]]; then  # acaba, pero otro proceso suyo se queda con la salida
  tail -f /dev/null 2> /dev/null &
  echo $! >> "$H/keepers"
elif [[ -n ${FAKE_HANG:-} ]]; then trap '' TERM; exec tail -f /dev/null; fi
exec "${@:4}"
""",
    "cp": 'exec "$REAL_CP" "$@"',
    "getent": """
if [[ -n ${2:-} ]]; then grep "^$2:" "$H/etc/passwd"; else cat "$H/etc/passwd"; fi
""",
    "ss": 'cat "$H/listen25"',
    "journalctl": 'cat "$H/journal"',
    "apt-config": """
echo 'APT::Architecture "amd64";'
cat "$H/etc/apt/apt.conf.d/"* 2> /dev/null || true
""",
    "apt-mark": '[[ $1 == showauto ]] && grep -qx "$2 auto" "$H/dpkg" && echo "$2"',
    "apt-cache": 'cat "$H/rdepends-${*: -1}"',
    "dpkg-query": """
case "$1 ${*: -1}" in
  "-W exim4"*) grep "^${*: -1}" "$H/dpkg" | sed 's/^\\([^ ]*\\) .*/ii  \\1/' ;;
  "-W "*) grep -q "^${*: -1} " "$H/dpkg" || exit 1; printf installed ;;
  "-S "*) grep "^[^ ]*: $2\\$" "$H/owners" ;;
esac
""",
    "apt-get": """
simulate=0 words=()
while (($#)); do
  case $1 in
    -s) simulate=1 ;;
    -o) shift ;;
    -*) ;;
    *) words+=("$1") ;;
  esac
  shift
done
if ((!simulate)); then
  # Como dpkg: si no puede escribir, se queda a medias.
  echo "apt-get works" || { touch "$H/half-installed"; exit 100; }
  if read -r -t 1 line; then echo "asked: $line" > "$H/asked"; fi
fi
case ${words[0]} in
  install)
    for p in "${words[@]:1}"; do echo "$p manual" >> "$H/dpkg"; done ;;
  purge)
    if ((simulate)); then
      if [[ -f $H/plan ]]; then cat "$H/plan"
      else for p in "${words[@]:1}"; do echo "Purg $p [4.98]"; done; fi
      exit
    fi
    for p in "${words[@]:1}"; do sed -i "/^$p /d" "$H/dpkg"; done
    : > "$H/listen25" ;;
  update)
    n=$(cat "$H/apt-busy" 2> /dev/null || echo 0)
    if ((n > 0)); then
      echo $((n - 1)) > "$H/apt-busy"
      echo "E: Could not get lock /var/lib/apt/lists/lock. It is held by process 7 (apt-get)"
      exit 100
    fi ;;
esac
""",
    "systemctl": """
units=$H/etc/systemd/system
case "$*" in
  "show -p StateChangeTimestamp"*) date -d "@$(cat "$H/ssh-read")" ;;
  "show -p NextElapse"*) echo "Sun 2026-12-27 04:00:00 UTC" ;;
  "reload-or-restart ssh.service" | "reload ssh.service")
    cat "$H"/etc/ssh/sshd_config.d/*.conf > "$H/sshd-running"
    date +%s > "$H/ssh-read"
    echo success > "$H/reload-result"
    echo running > "$H/active/ssh.service"
    if [[ $1 == reload ]]; then cp "$H/slow" "$H/reloading" 2> /dev/null || true; fi
    if [[ $1 == reload && -f $H/after-reload ]]; then
      mv "$H/after-reload" "$H/now"
      source "$H/now"
    fi ;;
  "show -p ReloadResult"*) cat "$H/reload-result" ;;
  "stop cayi-sshd-undo.service") rm -f "$H/active/cayi-sshd-undo.service" ;;
  "reset-failed "*) ;;
  "start --no-block cayi-sshd-undo.service") echo activating > "$H/active/${*: -1}" ;;
  "is-active ssh.service")
    n=$(cat "$H/reloading" 2> /dev/null || echo 0)
    if ((n > 0)); then echo $((n - 1)) > "$H/reloading"; echo reloading; exit 3; fi
    [[ -s $H/active/ssh.service ]] || { echo inactive; exit 3; }
    echo active ;;
  "restart systemd-journald.service") date +%s > "$H/journald-since" ;;
  "show -p ActiveEnterTimestamp --value systemd-journald.service")
    date -d "@$(cat "$H/journald-since" 2> /dev/null || echo 1000)" ;;
  "is-active --quiet systemd-journald.service") [[ ! -e $H/journald-dead ]] ;;
  "start dev-zram0.swap")
    grep -q '^zram-size = min(ram / 4, 1024)$' "$H/etc/systemd/zram-generator.conf" || exit 1
    grep -q '^systemd-zram-generator ' "$H/dpkg" || exit 1
    echo "/dev/zram0 partition 1003516 0 100" >> "$H/proc/swaps" ;;
  "is-active "*)
    if [[ -s $H/active/$2 ]]; then cat "$H/active/$2" | sed 's/running/active/'; else
      echo inactive; exit 3; fi ;;
  "is-enabled "*) [[ -e $H/enabled/$2 ]] || { echo disabled; exit 1; }; echo enabled ;;
  "enable "*) [[ -f $units/$2 ]] || exit 1; touch "$H/enabled/$2" ;;
  "restart "*) [[ -f $units/$2 ]] || exit 1; echo running > "$H/active/$2" ;;
  "disable --now "*) [[ -f $units/$3 ]] || exit 1; rm -f "$H/enabled/$3" "$H/active/$3" ;;
  daemon-reload) ;;
  *) echo "systemctl: not faked: $*" >&2; exit 99 ;;
esac
""",
}


class Server:
    """Un Debian 13 de juguete, recién instalado, con las órdenes falsas."""

    def __init__(self, folder: Path) -> None:
        """Crea la raíz, las órdenes falsas y server/host con las rutas de aquí (`code`)."""
        self.root = folder / "server"
        self.bin = folder / "bin"
        self.log = folder / "calls.log"
        self.code = folder / "code/server/host"
        self.conf = self.root / "etc/ssh/sshd_config.d/00-hardening.conf"
        self.undo = self.root / "var/lib/cayi-host/sshd-undo"
        self.units = self.root / "etc/systemd/system"
        for name in ("etc/ssh/sshd_config.d", "etc/default", "etc/systemd/system",
                     "etc/apt/apt.conf.d",
                     "run/systemd/system", "var/lib", "var/log", "proc/812",
                     "proc/sys/kernel/random", "enabled", "active",
                     "root/.ssh", "home/ops/.ssh"):  # fmt: skip
            (self.root / name).mkdir(parents=True)
        self.write("etc/os-release", 'ID=debian\nVERSION_ID="13"\n')
        self.write("etc/passwd", "".join(
            f"{name}:x:{uid}:{uid}::{self.root}/{home}:/bin/bash\n"
            for name, uid, home in (("root", 0, "root"), ("daemon", 1, "none"),
                                    ("ops", 1000, "home/ops"))))  # fmt: skip
        self.write("etc/ssh/sshd_config", f"Include {self.root}/etc/ssh/sshd_config.d/*.conf\n"
                   "KbdInteractiveAuthentication no\nX11Forwarding yes\n")  # fmt: skip
        self.write("etc/ssh/sshd_config.d/00-hardening.conf", HARDENING)
        self.write("etc/ssh/sshd_config.d/50-cloud-init.conf", "PasswordAuthentication yes\n")
        self.write("etc/default/ssh", "# Options to pass to sshd\nSSHD_OPTS=\n")
        self.sshd_reads()
        self.write("reload-result", "success\n")
        self.write("proc/sys/kernel/random/boot_id", "boot-1\n")
        self.now = 1000  # segundos desde el arranque; cada conexión llega 10 después
        self.write("active/ssh.service", "running\n")
        for home in ("root", "home/ops"):
            self.write(f"{home}/.ssh/authorized_keys", "\n".join(KEYS.values()) + "\n")
        self.write("proc/meminfo", "MemTotal:        4000000 kB\n")
        self.write("proc/swaps", "Filename Type Size Used Priority\n")
        self.write("dpkg", "exim4-base auto\nexim4-daemon-light auto\nbsd-mailx auto\n")
        self.write("owners", "exim4-daemon-light: /usr/sbin/exim4\npostfix: /usr/sbin/master\n")
        self.listen("/usr/sbin/exim4")
        self.write("journal", "")
        self.bin.mkdir()
        (folder / "sshd.py").write_text(SSHD)
        self.sshd_py = folder / "sshd.py"
        for name, body in STUBS.items():
            (self.bin / name).write_text(f"#!{shutil.which('bash')}\n{COMMON}\n{body}\n")
            (self.bin / name).chmod(0o755)
        self.code.mkdir(parents=True)
        for path in sorted((ROOT / "server/host").iterdir()):
            (self.code / path.name).write_text(self.rewrite(path.read_text()))

    def rewrite(self, text: str) -> str:
        """Cambia las rutas del sistema por las de aquí, y lo que exige ser root."""
        text = text.replace("/usr/sbin/sshd", str(self.bin / "sshd"))
        text = text.replace("/usr/bin/python3", str(self.bin / "python3"))
        text = SYSTEM.sub(f"{self.root}/", text)
        text = text.replace("timeout -k 2 10 ", "timeout -k 0.2 2 ")
        text = text.replace("timeout 12 ", "timeout 3 ")
        text = text.replace("$EUID", "${FAKE_EUID:-0}")
        return text.replace("! -user root", f"! -user ${{FAKE_OWNER:-{getpass.getuser()}}}")

    def write(self, name: str, text: str) -> None:
        """Escribe un archivo del servidor."""
        (self.root / name).write_text(text)

    def read(self, name: str) -> str:
        """Lee un archivo del servidor."""
        return (self.root / name).read_text()

    def listen(self, exe: str) -> None:
        """Pone a `exe` (pid 812) a escuchar en el 25."""
        link = self.root / "proc/812/exe"
        link.unlink(missing_ok=True)
        link.symlink_to(exe)
        self.write("listen25", 'LISTEN 0 20 127.0.0.1:25 0.0.0.0:* users:(("x",pid=812,fd=4))\n')

    def sshd_reads(self) -> None:
        """El sshd que corre acaba de leer sus archivos."""
        self.write("ssh-read", f"{int(time.time())}\n")

    def enters(self, pid: int, at: int) -> None:
        """El proceso `pid` pasa a ser el sshd-session de una conexión que entró en `at`."""
        folder = self.root / "proc" / str(pid)
        folder.mkdir(exist_ok=True)
        (folder / "comm").write_text("sshd-session\n")
        (folder / "stat").write_text(f"{pid} (sshd-session) S 1 {'0 ' * 17}{at * 100} 0\n")

    def env(self, port: int = 5001, **extra: str) -> dict[str, str]:
        """El entorno de una conexión: la distingue su puerto."""
        return {**os.environ, "H": str(self.root), "LOG": str(self.log),
                "SSHD_PY": str(self.sshd_py), "REAL_PYTHON": sys.executable,
                "REAL_CP": str(shutil.which("cp")),
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "SSH_CONNECTION": f"192.0.2.1 {port} 192.0.2.7 22", **extra}  # fmt: skip

    def setup(
        self, *args: str, port: int = 5001, since: int | None = None, **extra: str
    ) -> tuple[int, str]:
        """Ejecuta setup.sh desde una conexión nueva, o una que entró en el segundo `since`.

        Con CUT="1", nadie lee lo que escribe (la conexión está cortada).
        """
        self.now += 10
        if not (self.root / "proc/uptime").is_dir():
            self.write("proc/uptime", f"{self.now}.00 5.00\n")
        self.enters(os.getpid(), self.now - 1 if since is None else since)
        if extra.pop("HIDE", ""):  # quien lo lanza no cuelga de ningún sshd-session
            self.write(f"proc/{os.getpid()}/comm", "bash\n")
        cut = extra.pop("CUT", "") == "1"
        self.log.unlink(missing_ok=True)
        reader, writer = os.pipe()
        os.close(reader)
        result = subprocess.run(
            ["bash", str(self.code / "setup.sh"), *args], env=self.env(port, **extra),
            text=True, check=False, timeout=60, input="something typed\n",
            start_new_session=True,  # FAKE_KILL mata a todo su grupo
            stdout=writer if cut else subprocess.PIPE,
            stderr=writer if cut else subprocess.STDOUT,
        )  # fmt: skip
        os.close(writer)
        return result.returncode, "" if cut else result.stdout

    def fire(self, **extra: str) -> int:
        """Pasan los 5 minutos: si el temporizador sigue puesto, corre lo que dice su unidad."""
        if not (self.root / "active/cayi-sshd-undo.timer").exists():
            return -1
        [order] = re.findall(r"(?m)^ExecStart=/bin/bash (.*)$",
                             (self.units / "cayi-sshd-undo.service").read_text())  # fmt: skip
        return subprocess.run(["bash", order], env=self.env(5000, **extra), check=False,
                              capture_output=True, timeout=60).returncode  # fmt: skip

    def calls(self) -> list[str]:
        """Lo que se pidió a las órdenes falsas en la última pasada, en orden."""
        return self.log.read_text().splitlines() if self.log.exists() else []

    def files(self) -> dict[str, tuple[str, int]]:
        """Cada archivo del servidor (sin /proc), con su contenido y cuándo se escribió."""
        found = [p for p in sorted(self.root.rglob("*")) if p.is_file() and not p.is_symlink()]
        return {
            str(p.relative_to(self.root)): (p.read_text(), p.stat().st_mtime_ns)
            for p in found
            if self.root / "proc" not in p.parents
        }
