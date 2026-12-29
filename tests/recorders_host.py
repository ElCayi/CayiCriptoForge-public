"""El servidor de juguete de tests/alarms_host.py, para los grabadores de north.

Corre enteros install.sh, admin.sh y uninstall.sh de server/cayi-recorder, sin root. El systemd
falso lanza lo que diga el `ExecStart=` de la unidad puesta en ese momento: así se ve qué versión
graba de verdad tras una vuelta atrás. El binario es un script que escribe lo que escribiría el
grabador; `build` hace otro que falla de una forma (`MODES`).

Lo que no prueba: los permisos, los montajes, la red y systemd. Eso, en el servidor (jails.sh).
"""

import gzip
import hashlib
import json
import os
import re
import shutil
from pathlib import Path

from alarms_host import COMMIT, FAKE_JAIL_PY, ROOT, STUBS, Host

NEXT = "d1" * 20  # el commit de una actualización
CANDLES, MARK = "hl-candles", "hl-mark"
UNITS = ("cayi-candles.service", "cayi-candles.timer", "cayi-mark.service")
OWNERS = {
    **dict.fromkeys(("candles", "funding", "meta", "fees", "tmp"), f"{CANDLES}:{CANDLES}"),
    **dict.fromkeys(("marks", "marks-tmp"), f"{MARK}:{MARK}"),
}
# Cómo sale mal cada parte: `silent`, el mark arranca y no escribe un precio; `dead`, no arranca;
# `unsealed`, no puede sellar; `partial`, la pasada graba las velas y falla lo demás; `lost`, falta
# 1m; `refused`, la jaula corta la pasada; `killed`, muere con las velas ya selladas; `crashed`, el
# binario ni arranca.
MODES = ("good", "silent", "dead", "unsealed", "partial", "lost", "refused", "killed",
         "crashed")  # fmt: skip

BINARY = r"""#!@bash@
mode=@mode@
stamp() { date -u +%Y%m%dT%H%M%S.%3NZ; }
seal() {
  for f in "$1"/marks-tmp/*.jsonl; do
    [[ -e $f ]] || continue
    if [[ $mode == unsealed ]]; then
      echo "cannot seal $f: Invalid cross-device link" >&2
      bad=1
      continue
    fi
    name=${f##*/}
    gzip -nc "$f" > "$1/marks/${name%%Z*}Z_$(stamp).jsonl.gz" && unlink "$f" && echo "sealed $name"
  done
  exit "${bad:-0}"
}
price() { printf '{"t":%s,"mark":"49253.0","oracle":"49273.0"}\n' "$(date +%s%3N)"; }
[[ $mode != crashed ]] || exit 127
case "$1 ${4:-}" in
  "--version ") echo "cayi-recorder 0.1.0" ;;
  "mark --seal") seal "$3" ;;
  "mark --one-more") for f in "$3"/marks-tmp/*.jsonl; do price >> "$f"; done ;;
  "mark ")
    file=$3/marks-tmp/$(stamp).$FAKE_PID.jsonl
    printf '{"t":%s,"ev":"start","code":"x","pid":%s}\n' "$(date +%s%3N)" "$FAKE_PID" > "$file"
    if [[ $mode == unsealed ]]; then echo "cannot link from marks-tmp/ into $3/marks: EXDEV"; fi
    if [[ $mode != silent ]]; then price >> "$file"; fi ;;
  "candles ")
    if [[ $mode == refused ]]; then exit 159; fi
    end=$(date -u +%Y%m%dT%H%M%SZ)
    for what in candles/{1m,5m,15m,30m,1h,4h,1d} funding meta fees; do
      if [[ $mode == lost && $what == candles/1m ]]; then echo "1m: HTTP 500" >&2; continue; fi
      if [[ $mode == partial && $what == funding ]]; then echo "funding: HTTP 500" >&2; continue; fi
      mkdir -p "$3/$what"
      echo '[]' | gzip -n > "$3/$what/$end.json.gz"
      echo "${what#candles/}: 5000 candles 2026-12-10 12:05 -> 2026-12-27 20:40, 136844 bytes"
    done
    if [[ $mode == killed ]]; then exit 137; fi
    echo "done in 3 s, API weight 150"
    # Como `checks()`, en main.rs: con una sola URL, todo va a ella.
    others="healthcheck of meta, fees and funding"
    candles=$FAKE_CREDENTIALS/candles-healthcheck-url
    extras=$FAKE_CREDENTIALS/extras-healthcheck-url
    if [[ ! -s $extras ]]; then
      echo "$others: it has no URL; everything goes to the one of the candles"
    elif [[ ! -s $candles ]]; then
      echo "healthcheck of the candles: no hc-ping.com URL; everything goes to the other" >&2
    fi
    if [[ -s $candles || -s $extras ]]; then
      echo "healthcheck: ${FAKE_PING:-pinged}"
    else
      echo "healthcheck: no URL, no ping"
    fi
    if [[ -s $candles && -s $extras ]]; then echo "$others: ${FAKE_PING:-pinged}"; fi
    if [[ $mode == partial || $mode == lost ]]; then exit 1; fi ;;
  *) exit 2 ;;
esac
"""

SYSTEMCTL = r"""
echo "systemctl $*" >> "$LOG"
if [[ -n ${FAKE_FAIL:-} && $* == "$FAKE_FAIL" && ! -e $H/failed ]]; then
  touch "$H/failed"
  exit 1
fi
units=$H/etc/systemd/system
data=$H/var/lib/hl-recorder
command_of() { sed -n 's/^ExecStart=//p' "$units/$1"; }
pid() { cat "$H/mark.pid" 2> /dev/null || echo 0; }
stop_mark() {
  [[ $(pid) != 0 ]] || return 0
  echo 0 > "$H/mark.pid"
  # El que corría sella al parar: el de la versión con que arrancó, no el de ahora.
  "$(cat "$H/mark.exe")" mark --dir "$data" --one-more
  "$(cat "$H/mark.exe")" mark --dir "$data" --seal >> "$H/journal-cayi-mark.service"
}
start_mark() {
  [[ -e $units/cayi-mark.service ]] || exit 5
  read -r -a run <<< "$(command_of cayi-mark.service)"
  exe=$(readlink -f "${run[0]}")
  if grep -q '^mode=dead' "$exe"; then return 0; fi
  n=$(($(cat "$H/pids" 2> /dev/null || echo 100) + 1))
  echo "$n" | tee "$H/pids" > "$H/mark.pid"
  echo "$exe" > "$H/mark.exe"
  FAKE_PID=$n "$exe" "${run[@]:1}" > "$H/journal-cayi-mark.service" 2>&1
}
is_on() {
  if [[ $1 == cayi-mark.service ]]; then [[ $(pid) != 0 ]]; else [[ -e $H/active/$1 ]]; fi
}
turn_on() {
  if [[ $1 != cayi-mark.service ]]; then
    touch "$H/active/$1"
  elif ! is_on "$1"; then
    start_mark
  fi
}
turn_off() {
  if [[ $1 != cayi-mark.service ]]; then rm -f "$H/active/$1"; else stop_mark; fi
}
mkdir -p "$H/active"
case "$*" in
  "show -p MainPID --value cayi-mark.service") pid ;;
  "show -p MemoryPeak"*) echo 7340032 ;;
  "show -p MemoryCurrent"*) printf 'MemoryCurrent=1\nMemoryPeak=2\n' ;;
  "show -p ActiveState"*) if is_on "${*: -1}"; then echo active; else echo inactive; fi ;;
  "show -p ExecMainStatus"*) cat "$H/pass.code" ;;
  "cat cayi-"*) cat "$units/$2" ;;
  "start cayi-probe-"*)
    "$REAL_PYTHON" "$FAKE_JAIL_PY" "$H/run/systemd/system/$2" > "$H/journal-$2" ;;
  "start cayi-candles.service")
    read -r -a run <<< "$(command_of cayi-candles.service)"
    code=0
    export FAKE_CREDENTIALS=$H/etc/cayi-recorder
    "${run[@]}" > "$H/journal-cayi-candles.service" 2>&1 || code=$?
    echo "$code" > "$H/pass.code"
    exit "$((code != 0))" ;;
  "restart --no-block cayi-mark.service") stop_mark; start_mark ;;
  "is-enabled "*) [[ -e $H/enabled/$2 ]] || { echo disabled; exit 1; }; echo enabled ;;
  # FAKE_STATE: cómo dice que está el mark, p. ej. relanzándose.
  "is-active cayi-mark.service")
    if [[ -n ${FAKE_STATE:-} ]]; then echo "$FAKE_STATE"; exit 3; fi ;;&
  "is-active --quiet "*) is_on "$3" || exit 3 ;;
  "is-active "*) if is_on "${*: -1}"; then echo active; else echo inactive; exit 3; fi ;;
  enable*)
    shift; now=0
    for u; do
      if [[ $u == --now ]]; then now=1; continue; fi
      touch "$H/enabled/$u"
      if ((now)); then turn_on "$u"; fi
    done ;;
  disable* | stop*)
    order=$1; shift; now=0
    if [[ $order == stop ]]; then now=1; fi
    for u; do
      if [[ $u == --now ]]; then now=1; continue; fi
      if [[ $order == disable ]]; then rm -f "$H/enabled/$u"; fi
      if ((now)); then turn_off "$u"; fi
    done ;;
esac
"""

JOURNALCTL = r"""
echo "journalctl $*" >> "$LOG"
if [[ $1 == -u ]]; then cat "$H/journal-$2" 2> /dev/null || true; fi
"""


def fake_jail() -> str:
    """El de las alarmas, con las carpetas y los usuarios de aquí, y con las credenciales."""
    text = FAKE_JAIL_PY
    for old, new in (
        ("/var/lib/cayi-alarms", "/var/lib/hl-recorder"),
        ('    "plain": ([], []),', '    "plain": ([], []),\n'
         '    "hl-candles": (["candles", "marks"], ["candles"]),\n'
         '    "hl-mark": (["marks", "candles"], ["marks"]),'),
        ('    if what == "status":', '    if value.startswith("%d/"):\n'
         '        loaded = f"LoadCredential={value[3:]}:" in unit and "credentials" not in wrong\n'
         '        return "read" if loaded else "missing"\n'
         '    if value.endswith("/run/dbus"):\n'
         '        return "refused" if value in hidden else "read"\n'
         '    if what == "status":'),
        ('    print("probe", test, answer(*test.split(":", 1)))',
         '    loaded = os.environ["H"] + "/run/credentials/cayi-probe-1.service"\n'
         '    where = test.replace("%d", loaded)\n'
         '    print("probe", where, answer(*test.split(":", 1)))'),
    ):  # fmt: skip
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return text


class Recorders(Host):
    """El servidor de juguete, con lo que manda deploy-recorders.sh."""

    def __init__(self, folder: Path) -> None:
        """Crea el servidor y lo que llegaría en el tar (`sent`), con un binario que va bien."""
        super().__init__(folder)
        self.state = self.root / "var/lib/hl-recorder"
        self.base = self.root / "opt/cayi-recorder"
        self.etc = self.root / "etc/cayi-recorder"
        self.fake_jail.write_text(fake_jail())
        (self.root / "etc/ssl/certs").mkdir(parents=True)
        (self.root / "etc/ssl/certs/ca-certificates.crt").write_text("a CA\n")
        openssl = (
            'case $1 in version) echo "OpenSSL 3.5.10 1 Dec 2026" ;; *) echo " -nocommands" ;; esac'
        )
        stubs = {"systemctl": SYSTEMCTL, "journalctl": JOURNALCTL, "openssl": openssl,
                 "timedatectl": 'echo "${FAKE_NTP:-yes}"'}  # fmt: skip
        assert set(stubs) & set(STUBS) == {"systemctl", "journalctl"}
        for name, body in stubs.items():
            (self.bin / name).write_text(f"#!{shutil.which('bash')}\n{body}\n")
            (self.bin / name).chmod(0o755)

    def _send(self) -> None:
        """Deja en `sent` lo que manda deploy-recorders.sh, con las rutas cambiadas."""
        for name in sent_files():
            target = self.sent / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(self.rewrite((ROOT / name).read_text(), target.name))
            target.chmod((ROOT / name).stat().st_mode & 0o777)
        (self.sent / "build").mkdir()
        self.build("good")

    def build(self, mode: str) -> None:
        """Cambia el binario que se manda por uno que se porta como `mode`."""
        assert mode in MODES
        text = BINARY.replace("@bash@", shutil.which("bash") or "").replace("@mode@", mode)
        binary = self.sent / "build/cayi-recorder"
        binary.write_text(text)
        binary.chmod(0o755)
        sha = hashlib.sha256(text.encode()).hexdigest()
        (self.sent / "build/cayi-recorder.sha256").write_text(f"{sha}  cayi-recorder\n")

    def install(self, commit: str = COMMIT, **env: str) -> tuple[int, str]:
        """Ejecuta install.sh con lo de `sent`."""
        script = self.sent / "server/cayi-recorder/install.sh"
        return self.run(script, commit, str(self.sent), **env)

    def uninstall(self, *args: str, **env: str) -> tuple[int, str]:
        """Ejecuta el uninstall.sh del commit, como deploy-recorders.sh."""
        return self.run(self.sent / "server/cayi-recorder/uninstall.sh", *args, **env)

    def change(self) -> None:
        """Cambia un poco cada unidad de `sent`: lo que llegaría con otro commit."""
        for unit in UNITS:
            path = self.sent / "server/cayi-recorder" / unit
            path.write_text(path.read_text() + "# another commit\n")

    def installed(self) -> dict[str, str]:
        """Lo que una vuelta atrás devuelve: unidades, `current`, lo activado y lo comprobado."""
        found = {p.name: p.read_text() for p in (self.root / "etc/systemd/system").iterdir()}
        current, record = self.base / "current", self.base / "jails-checked"
        found["current"] = os.readlink(current) if current.is_symlink() else "none"
        found["checked"] = record.read_text() if record.exists() else "nothing"
        for kind in ("enabled", "active"):
            folder = self.root / kind
            names = sorted(p.name for p in folder.iterdir()) if folder.exists() else []
            found[kind] = " ".join(names)
        found["mark runs"] = self.running()
        return found

    def running(self) -> str:
        """El commit del grabador del mark que está en marcha; nada si no hay ninguno."""
        pid = self.root / "mark.pid"
        if not pid.exists() or pid.read_text().strip() == "0":
            return ""
        return Path((self.root / "mark.exe").read_text().strip()).parent.name

    def mark_lines(self) -> list[dict]:
        """Todas las líneas del mark grabadas, selladas o no, en orden."""
        files = sorted([*(self.state / "marks").iterdir(), *(self.state / "marks-tmp").iterdir()])
        texts = [gzip.decompress(p.read_bytes()) if p.suffix == ".gz" else p.read_bytes()
                 for p in files]  # fmt: skip
        return [json.loads(line) for text in texts for line in text.splitlines()]

    def recorded(self) -> dict[str, bytes]:
        """Cada archivo sellado, por su nombre, con su contenido."""
        return {str(p.relative_to(self.state)): p.read_bytes()
                for p in self.state.rglob("*.gz") if p.is_file()}  # fmt: skip


def sent_files() -> list[str]:
    """Lo que dice deploy-recorders.sh que viaja, sin fiarse de una segunda lista aquí."""
    text = (ROOT / "scripts/deploy-recorders.sh").read_text()
    found = re.search(r"^sent=\((.*?)\)$", text, re.M | re.S)
    assert found
    names = []
    for word in found[1].split():
        match = re.fullmatch(r"([^{]*)\{(.*)\}(.*)", word)
        assert match, word
        names += [f"{match[1]}{part}{match[3]}" for part in match[2].split(",")]
    return names
