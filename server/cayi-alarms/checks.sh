# shellcheck shell=bash
# Lo que install.sh y admin.sh comprueban del host y dicen en su salida, aparte para probarlo sin
# root (tests/test_cayi_alarms_scripts.py). Se carga con `source`; solo define funciones.
#
# Dos cosas que el contenedor de prueba no pudo comprobar y que la primera instalación en el
# servidor tiene que enseñar (docs/servidor.md, "Qué mirar en la salida de la primera instalación"):
# que LoadCredential= funciona y que la reserva de memoria de sshd del host vale para el sshd que
# escucha.

reserve_min=33554432 # el MemoryMin=32M de server/host/
reserve_oom=-900     # el oom_score_adj más alto que vale (OpenSSH se pone a -1000)
# Donde systemd deja la copia del token para cayi-notify (LoadCredential=).
notify_copy=/run/credentials/cayi-notify.service/telegram-token

# Dice en qué estado está la credencial `nombre` en una línea "credentials: a (present), b (empty)"
# (la que escribe cayi-notify al arrancar, o la del final de fetch.sh): present, empty o missing.
credential_state() { # línea, nombre
  if [[ $1 =~ (^|[ ,:])$2\ \((present|empty)\)(,|$) ]]; then
    echo "${BASH_REMATCH[2]}"
  else
    echo missing
  fi
}

# Corre una orden como un usuario de las alarmas, desde /: runuser se quedaría en la carpeta de
# root. Todo lo de dentro de live/, seen/, state/ y outbox/alarms/ se lee y se escribe así, como su
# dueño: quien controla una carpeta puede poner en ella un symlink, y root lo seguiría.
as_user() { # usuario, orden...
  local user=$1
  shift
  (cd / && runuser -u "$user" -- "$@")
}

# Los usuarios de la lista que pueden leer `archivo`; con root, `can_read` pregunta como cada uno.
# Antes, que ese usuario sí lee algo que leen todos: si no, un `runuser` que falla parecería un "no
# lo lee". Sale con 1, tras decirlo, si no se le puede preguntar.
can_read() { runuser -u "$1" -- test -r "$2" 2> /dev/null; }
readers() { # archivo, usuarios…
  local file=$1 user found=()
  shift
  for user in "$@"; do
    if ! can_read "$user" /etc/passwd; then
      echo "NOT CHECKED: who reads $file: $user cannot even read /etc/passwd (does runuser work?)" >&2
      return 1
    fi
    if can_read "$user" "$file"; then found+=("$user"); fi
  done
  echo "${found[*]}"
}

# Dice si la reserva de sshd del host (server/host/, docs/servidor.md, "Puesta a punto de un
# servidor nuevo (Debian 13)", paso 7) vale para el sshd que escucha, leída de verdad: memory.min a
# lo largo de su cadena de cgroups hasta la raíz (un memory.min solo protege si sus antepasados lo
# tienen) y su oom_score_adj (OpenSSH se pone a -1000; vale hasta -900). Solo lee y lo dice: una
# línea "sshd reserve: applied (…)" y 0, o "sshd reserve: NOT applied (…)" y 1.
sshd_reserve() { # pid, [raíz de /proc], [raíz de los cgroups]
  local pid=$1 proc=${2:-/proc} cgroups=${3:-/sys/fs/cgroup} cgroup cg min oom
  local wrong=() chain=()
  if [[ ! $pid =~ ^[1-9][0-9]*$ ]]; then
    echo "sshd reserve: NOT applied (ssh.service is not running)"
    return 1
  fi
  cgroup=$(sed -n 's/^0:://p' "$proc/$pid/cgroup" 2> /dev/null || true)
  if [[ -z $cgroup || $cgroup == / ]]; then
    wrong+=("no cgroup v2 for sshd pid $pid")
  fi
  # La raíz no tiene memory.min: se para antes.
  cg=$cgroup
  while [[ -n $cg && $cg != / ]]; do
    min=$(cat "$cgroups$cg/memory.min" 2> /dev/null || echo "?")
    chain+=("$cg $min")
    if [[ ! $min =~ ^[0-9]+$ ]] || ((min < reserve_min)); then
      wrong+=("memory.min of $cg is $min")
    fi
    cg=${cg%/*}
  done
  oom=$(cat "$proc/$pid/oom_score_adj" 2> /dev/null || echo "?")
  if [[ ! $oom =~ ^-?[0-9]+$ ]] || ((oom > reserve_oom)); then
    wrong+=("sshd pid $pid has oom_score_adj $oom")
  fi
  local said
  said=$(printf '%s, ' "${chain[@]}")
  if ((${#wrong[@]})); then
    local joined
    joined=$(printf '%s; ' "${wrong[@]}")
    echo "sshd reserve: NOT applied (${joined}wanted memory.min >= $reserve_min up to the root" \
      "and oom_score_adj <= $reserve_oom; docs/servidor.md, \"Puesta a punto…\", step 7)"
    return 1
  fi
  echo "sshd reserve: applied (memory.min ${said%, }; oom_score_adj $oom for sshd pid $pid)"
}

# Los DNS de este servidor que la unidad (un archivo) no dejaría alcanzar: caen en su
# IPAddressDeny= y no en su IPAddressAllow=. Uno por línea. Sale con 1 si son todos: sin DNS no
# llegaría a ningún sitio; con 3 si queda alguno bueno, que glibc prueba después; callado y con 0 si
# no hay ninguno; con 2, tras decirlo, si no se puede saber. glibc solo usa los tres primeros
# `nameserver`, y sin ninguno pregunta a 127.0.0.1.
dns_denied() { # unidad, [resolv.conf], [python3]
  local unit=$1 resolv=${2:-/etc/resolv.conf} python=${3:-/usr/bin/python3} servers
  if ! servers=$(awk '$1 == "nameserver" {print $2}' "$resolv"); then
    echo "install: cannot read $resolv, so the DNS cannot be checked" >&2
    return 2
  fi
  "$python" -I -c '
import ipaddress, sys
# Los nombres de systemd.resource-control(5).
NAMES = {
    "any": ["0.0.0.0/0", "::/0"], "localhost": ["127.0.0.0/8", "::1/128"],
    "link-local": ["169.254.0.0/16", "fe80::/64"], "multicast": ["224.0.0.0/4", "ff00::/8"],
}
def nets(text):
    return [ipaddress.ip_network(n) for word in text.split() for n in NAMES.get(word, [word])]
try:
    deny, allow = nets(sys.argv[1]), nets(sys.argv[2])
    servers = [ipaddress.ip_address(s.split("%")[0]) for s in sys.argv[3].split()[:3] or ["127.0.0.1"]]
except ValueError as exc:
    sys.exit(print(f"install: cannot check the DNS: {exc}", file=sys.stderr) or 2)
def inside(ip, where):
    return any(ip.version == n.version and ip in n for n in where)
bad = [str(s) for s in servers if inside(s, deny) and not inside(s, allow)]
print("\n".join(bad), end="\n" if bad else "")
sys.exit(0 if not bad else 1 if len(bad) == len(servers) else 3)' \
    "$(sed -n 's/^IPAddressDeny=//p' "$unit")" "$(sed -n 's/^IPAddressAllow=//p' "$unit")" \
    "$servers"
}

# Lo que escribió cayi-notify desde la hora `desde` (s).
notify_journal() { journalctl -u cayi-notify.service --since "@$1" --no-pager -o cat 2> /dev/null; }

# Dice si cayi-notify, arrancado desde la hora `desde` (s), ve su token por LoadCredential= (la
# línea "credentials: …" que escribe al arrancar, sin enseñar nada) y que los otros usuarios no
# lo leen donde systemd lo deja. Una línea "ok: …" y 0, o lo que falla y 1.
notify_credentials() { # desde, usuarios que no deben leerlo…
  local since=$1 line token who copy=$notify_copy
  shift
  line=$(notify_journal "$since" | sed -n 's/^cayi-notify: \(credentials: .*\)$/\1/p' | tail -n 1)
  token=$(credential_state "$line" telegram-token)
  if [[ $token != present ]]; then
    echo "cayi-notify credentials: NOT working: LoadCredential= does not give it the bot token" \
      "(${line:-no credentials line in its journal})" >&2
    return 1
  fi
  if [[ ! -e $copy ]]; then
    echo "NOT CHECKED: cayi-notify sees its bot token, but systemd's copy is not in $copy, so who else" \
      "reads it is not known" >&2
    return 1
  fi
  who=$(readers "$copy" "$@") || return 1
  if [[ -n $who ]]; then
    echo "cayi-notify credentials: $who can read $copy" >&2
    return 1
  fi
  echo "ok: LoadCredential= works: cayi-notify sees its bot token, and $* cannot read it ($line)"
}

# Espera, hasta `segundos` (60), al primer ciclo de cayi-notify arrancado desde la hora `desde`
# (s): la línea "first cycle done", que escribe cuando ya ha preguntado a Telegram (getUpdates).
# Falla, enseñando las líneas, si su journal desde entonces trae un "no" de Telegram al token
# ("getUpdates: …") o al chat ("chat …: Telegram refuses …"), o un fallo del camino
# ("Telegram: …"); o si no llega a acabarlo. Una línea "ok: …" y 0 si no.
notify_first_cycle() { # desde, [segundos]
  local since=$1 wait=${2:-60} i lines bad
  for ((i = 0; ; i++)); do
    lines=$(notify_journal "$since")
    if grep -q '^cayi-notify: first cycle done' <<< "$lines" || ((i >= wait)); then break; fi
    sleep 1
  done
  bad=$(grep -E '^cayi-notify: (getUpdates: |Telegram: |chat -?[0-9]+: Telegram refuses)' \
    <<< "$lines" || true)
  if [[ -n $bad ]]; then
    echo "cayi-notify: Telegram does not take it (look at the bot token or routes.json):" >&2
    echo "$bad" >&2
    return 1
  fi
  if ! grep -q '^cayi-notify: first cycle done' <<< "$lines"; then
    echo "cayi-notify: no first cycle in $wait s (journalctl -u cayi-notify)" >&2
    return 1
  fi
  echo "ok: Telegram takes the bot token (cayi-notify's first getUpdates went through)"
}

# Espera, hasta `segundos` (60), a que cayi-notify, arrancado desde la hora `desde` (s), diga si el
# servidor de correo le deja entrar en la cuenta. Una línea "ok: …" y 0, o lo que falló y 1. Las
# líneas del correo no llevan nunca una dirección.
notify_email() { # desde, [segundos]
  local since=$1 wait=${2:-60} i line
  for ((i = 0; ; i++)); do
    line=$(notify_journal "$since" \
      | grep -E '^cayi-notify: email: (the server takes the login|not working: |off: )' | tail -n 1)
    if [[ -n $line ]] || ((i >= wait)); then break; fi
    sleep 1
  done
  if [[ $line == *"the server takes the login"* ]]; then
    echo "ok: the mail server takes the login (nothing was sent)"
    return 0
  fi
  echo "${line:-cayi-notify: no word about email in $wait s (journalctl -u cayi-notify)}" >&2
  return 1
}

# Lista lo que el intérprete de un venv ejecutaría al arrancar sin que nadie lo pida: los `*.pth`
# (sus líneas `import`), `sitecustomize` y `usercustomize` (también como paquete o compilado), a
# cualquier profundidad. Sale con 1 y lo dice si hay algo; con 0, callado, si no.
startup_hooks() { # venv
  local found
  found=$(find "$1" \( -name '*.pth' -o -name 'sitecustomize*' -o -name 'usercustomize*' \) -print)
  if [[ -n $found ]]; then
    echo "install: $1 has files its python runs when it starts (a .pth, sitecustomize or" \
      "usercustomize), and root must never start it:"$'\n'"$found" >&2
    return 1
  fi
}

# Quita pip de un venv borrando sus archivos, sin arrancar su intérprete (startup_hooks). Sale con 1
# si queda algo suyo.
remove_pip() { # venv
  local venv=$1 left
  rm -rf -- "$venv"/lib/python3*/site-packages/pip "$venv"/lib/python3*/site-packages/pip-*.dist-info
  rm -f -- "$venv"/bin/pip "$venv"/bin/pip3 "$venv"/bin/pip3.*
  left=$(find "$venv" \( -path '*/site-packages/pip' -o -path '*/site-packages/pip-*' \
    -o -path "$venv/bin/pip*" \) -print)
  [[ -z $left ]] || { echo "install: pip is still in $venv:"$'\n'"$left" >&2; return 1; }
}

# Espera, hasta `segundos`, a que no corra ningún ciclo del vivo. Un oneshot que corre está
# `activating` (y `deactivating` en su ExecStopPost), no `active`: `is-active` no sirve para esto.
# Sale con 0 si los dos están parados; con 1, tras decirlo, si no o si no se puede saber.
wait_idle() { # segundos
  local i states
  for ((i = 0; ; i++)); do
    states=$(systemctl show -p ActiveState --value cayi-alarms.service \
      cayi-alarms-fetch.service) || {
      echo "systemd does not say whether a live cycle is running" >&2
      return 1
    }
    # *activating* también es deactivating.
    [[ $states == *activating* ]] || return 0
    ((i < $1)) || break
    sleep 1
  done
  echo "a live cycle is still running after $1 s: $(tr '\n' ' ' <<< "$states")" >&2
  return 1
}

# Lee live/last-cycle como el usuario del vivo; vacío y 1 si no está o no lo deja leer. Con tope de
# tiempo y de tamaño: podría haber puesto ahí una tubería o un archivo sin fin.
last_cycle() { # carpeta de estado, usuario del vivo
  as_user "$2" timeout 5 head -c 200 -- "$1/live/last-cycle" 2> /dev/null | tr -d '\0'
}

# Lee una línea de last-cycle (record-cycle.sh) y dice cómo fue el ciclo, "resultado estado pico
# veces-en-MemoryMax", solo si **empezó** desde la hora `desde` (s): el de un ciclo que ya corría
# al conmutar, o de antes, o una línea que no se entiende, da "not-run - 0 0".
cycle_outcome() { # línea, desde
  local at result status peak at_max started
  read -r at result _ status peak at_max started <<< "$1"
  if [[ ! ${at:-} =~ ^[0-9]{1,12}$ || ! ${started:-} =~ ^[0-9]{1,12}$ ]] \
    || ((10#$started < $2)); then
    echo "not-run - 0 0"
    return 0
  fi
  [[ $result =~ ^[a-z-]{1,32}$ && $status =~ ^[A-Za-z0-9-]{1,16}$ ]] || result=unknown status=-
  [[ ${peak:-} =~ ^[0-9]{1,15}$ ]] || peak=0
  [[ ${at_max:-} =~ ^[0-9]{1,15}$ ]] || at_max=0
  echo "$result $status $((10#$peak)) $((10#$at_max))"
}

# Dice si un ciclo que falló lo cortó su jaula, por lo que se ve fuera: su estado de salida, o lo
# que escribieron él y systemd en el journal. Callado si no parece eso.
jail_hint() { # estado de salida, líneas del journal
  if [[ $1 == SYS || $2 == *status=31/SYS* ]]; then
    echo "THE JAIL CUT IT: a system call that its SystemCallFilter= refuses (SIGSYS). Which one:" \
      "journalctl -k | grep SECCOMP, or coredumpctl info"
  fi
  if [[ $2 == *"Address family not supported"* || $2 == *EAFNOSUPPORT* ]]; then
    echo "THE JAIL CUT IT: it wanted a socket, and its RestrictAddressFamilies= refuses it" \
      "(EAFNOSUPPORT, above)"
  fi
}

# Dice en una línea cómo fue el último ciclo, con lo que hay en last-cycle. Lo escribe el vivo, así
# que no se cree: sin comprobar antes que son cifras, `$((…))` ejecutaría como root lo que trajera
# (`a[$(orden)]`), y el resto podría llevar secuencias de control a la terminal.
last_cycle_text() { # línea, ahora (s)
  if [[ ! $1 =~ ^([0-9]{1,12})\ ([a-z-]{1,32})\ ([a-z-]{1,16})\ ([A-Za-z0-9-]{1,16})\ ([0-9]{1,15})\ ([0-9]{1,15})\ [0-9]{1,12}$ ]]; then
    echo "last live cycle: its line in live/last-cycle is not one of record-cycle.sh"
    return 0
  fi
  echo "last live cycle: ${BASH_REMATCH[2]} (${BASH_REMATCH[3]} ${BASH_REMATCH[4]})," \
    "$(($2 - 10#${BASH_REMATCH[1]})) s ago, memory peak" \
    "$((10#${BASH_REMATCH[5]} / 1048576)) MiB (with cache)," \
    "$((10#${BASH_REMATCH[6]})) times at MemoryMax"
}
