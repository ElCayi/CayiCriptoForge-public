#!/usr/bin/env bash
# Instala o actualiza las alarmas en vivo en el servidor: el pedido de velas (fetch.sh), el vivo
# en Python, su poda y el repartidor (cayi-notify), cada uno con su unidad y su usuario
# (docs/servidor.md, "Las alarmas"). Corre como root; lo lanza scripts/deploy-alarms.sh desde el
# PC con lo de un commit de origin/main ya extraído en un temporal, más lo que construyó el PC
# (build/: requirements.txt, manifest.txt, la rueda de cayiforge y el binario de cayi-notify, con
# sus sha256).
#
#   install.sh <commit> <directorio extraído>
#
# Primero comprueba sin tocar nada (y lee si el host tiene la reserva de memoria de sshd, que no
# es suya); luego añade lo que falte (usuarios, carpetas, el código en /opt/cayi-alarms/<commit>
# con su venv y los configs), conmuta (unidades y los symlinks current), lanza un ciclo de prueba
# midiendo su memoria y su tiempo, prueba las jaulas desde dentro (jails.sh), y solo entonces activa
# los timers y el repartidor. Si algo de eso falla, pasa del techo o no se pudo comprobar, vuelve a
# la versión anterior (o lo quita todo, si era la primera) y sale con 1. Los datos no se tocan.
# -E: la trampa de ERR también salta dentro de funciones.
set -Eeuo pipefail
umask 022
# Con la conexión cortada, escribir daría SIGPIPE, que mata bash sin pasar por la vuelta atrás.
# Ignorado, la escritura falla con EPIPE: un error más, que la dispara (como el grabador).
trap '' PIPE

base=/opt/cayi-alarms
pip_cache=$base/pip-cache # las ruedas bajadas, por hash de requirements.txt
configs=$base/configs
units=/etc/systemd/system
state=/var/lib/cayi-alarms
etc_alarms=/etc/cayi-alarms
etc_notify=/etc/cayi-notify
live_user=cayi-alarms
fetch_user=cayi-alarms-fetch
notify_user=cayi-notify
group=cayi-alarms # el del vivo; el pedido de velas lo tiene de primario y el repartidor, de más
units_installed=(cayi-alarms-fetch.service cayi-alarms.service cayi-alarms.timer
  cayi-alarms-prune.service cayi-alarms-prune.timer cayi-notify.service)
timers=(cayi-alarms.timer cayi-alarms-prune.timer)
scripts=(fetch.sh record-cycle.sh admin.sh install.sh uninstall.sh checks.sh jails.sh
  jail-probe.sh)
notify_scripts=(telegram.sh healthcheck.sh email.sh)
built=(requirements.txt manifest.txt cayi-notify cayi-notify.sha256 cayiforge.sha256)
python_wanted=3.13 # el de Debian 13: manifest.txt y las ruedas son para él
max_cycle_s=50     # pedir las velas y el ciclo tienen que caber en el minuto del timer

fail() {
  echo "install: $*" >&2
  exit 1
}

commit=${1:-}
src=${2:-}
[[ $commit =~ ^[0-9a-f]{40}$ ]] || fail "the first argument must be a full commit hash"
[[ $EUID -eq 0 ]] || fail "run it as root"
[[ -d $src ]] || fail "$src is not a directory"
# Root va a ejecutar lo de $src: si algo es de otro, ese otro decide qué ejecuta (deploy-alarms.sh
# lo extrae sin los dueños del tar).
foreign=$(find "$src" ! -user root -print -quit)
[[ -z $foreign ]] || fail "$foreign is not root's: whoever owns it could change what root runs." \
  "Nothing changed"
code=$src/server/cayi-alarms
build=$src/build
regular() { [[ -f $1 && ! -L $1 ]] || fail "$1 is missing or not a regular file"; }
for f in "${scripts[@]}" "${units_installed[@]}"; do regular "$code/$f"; done
for f in "${notify_scripts[@]}"; do regular "$src/server/cayi-notify/scripts/$f"; done
for f in "${built[@]}"; do regular "$build/$f"; done
regular "$src/configs/alarms/live.toml"
# shellcheck source=server/cayi-alarms/checks.sh
source "$code/checks.sh"
# shellcheck source=server/cayi-alarms/jails.sh
source "$code/jails.sh"

echo "== 1. Checks (nothing changes yet)"
/usr/bin/python3 -I -c "import sys; sys.exit(f'{sys.version_info[0]}.{sys.version_info[1]}' != '$python_wanted')" \
  || fail "/usr/bin/python3 must be $python_wanted (manifest.txt and the wheels are for it)"
/usr/bin/python3 -I -c 'import ensurepip, venv' 2> /dev/null \
  || fail "python3 cannot make a venv with pip: it needs Debian's python3-venv (apt install python3-venv)"
for tool in curl gzip sha256sum runuser systemd-analyze awk getent; do
  command -v "$tool" > /dev/null || fail "$tool is missing"
done
wheel=$(sed -n 's/^[0-9a-f]\{64\}  \(cayiforge-[A-Za-z0-9_.]*-py3-none-any\.whl\)$/\1/p' \
  "$build/cayiforge.sha256")
[[ -n $wheel ]] && regular "$build/$wheel"
(cd "$build" && sha256sum --check --strict --quiet cayiforge.sha256 cayi-notify.sha256) \
  || fail "the wheel or the cayi-notify binary is not the one the PC built (sha256)"
for knob in protected_hardlinks protected_symlinks; do
  [[ $(< "/proc/sys/fs/$knob") == 1 ]] || fail "fs.$knob must be 1 (sysctl)"
done
systemctl cat ssh.service > /dev/null 2>&1 || fail "there is no ssh.service"
# Root cambia dueños en $state al reinstalar tras un uninstall: un hardlink ahí a un archivo de
# root se lo regalaría al servicio (como en el grabador).
if [[ -d $state ]]; then
  linked=$(find "$state" -xdev -type f -links +1 -print)
  [[ -z $linked ]] || fail "files with more than one hard link in $state, not touching it:"$'\n'"$linked"
fi
# Las dos que salen a internet tienen cerradas las redes internas: el DNS no puede estar ahí.
for u in cayi-alarms-fetch.service cayi-notify.service; do
  dns=0
  denied=$(dns_denied "$code/$u") || dns=$?
  ((dns != 2)) || fail "cannot tell whether $u reaches this server's DNS (above). Nothing changed"
  if ((dns == 3)); then
    echo "WARNING: $u cannot use ${denied//$'\n'/, } (in /etc/resolv.conf): it is in a network that" \
      "it denies. It has another DNS; step 5 tries it for real" >&2
    dns=0
  fi
  ((dns == 0)) || fail "the DNS of this server (${denied//$'\n'/, }, in /etc/resolv.conf) is in a" \
    "network that $u denies, so it could not reach anything. Add it to IPAddressAllow= in" \
    "server/cayi-alarms/cayi-alarms-fetch.service and cayi-notify.service (a reviewed commit)." \
    "Nothing changed"
done
echo "ok: python3 $python_wanted with venv, tools, sha256 of what the PC built, protected links," \
  "ssh.service, no hard links in $state, a DNS its units can reach"
free -m
# La reserva de sshd es del host (su puesta a punto): aquí solo se lee y se dice, sin tumbar nada.
sshd_reserve "$(systemctl show -p MainPID --value ssh.service)" || true

echo "== 2. Users, folders and code in $base/$commit"
if ! getent group "$group" > /dev/null; then groupadd --system "$group"; fi
for u in "$live_user" "$fetch_user"; do
  if ! id -u "$u" > /dev/null 2>&1; then
    useradd --system --gid "$group" --home-dir /nonexistent --no-create-home \
      --shell /usr/sbin/nologin "$u"
    echo "created system user $u"
  fi
done
if ! id -u "$notify_user" > /dev/null 2>&1; then
  useradd --system --user-group --home-dir /nonexistent --no-create-home \
    --shell /usr/sbin/nologin "$notify_user"
  echo "created system user $notify_user"
fi
# Para las recetas a mano (runuser -u cayi-notify): la unidad ya lo pone (SupplementaryGroups=).
usermod --append --groups "$group" "$notify_user"

# ops entra sin root a mirar (status, pull-state y el journal): lee lo del grupo del vivo, donde no
# hay secretos; ni state/ (0700 del repartidor) ni /etc/cayi-*. Lo comprueba jails.sh.
if id -u ops > /dev/null 2>&1; then
  usermod --append --groups "$group,systemd-journal" ops
else
  echo "there is no user ops: status and pull-state need it (docs/servidor.md, step 2)"
fi

# Las carpetas. La raíz y outbox/ son de root, así que nadie más puede cambiar qué hay en ellas:
# solo ahí crea root, y nunca dentro de las de un servicio, que son las cuatro de adopt.
own() { # carpeta: de root, y del grupo para pasar por ella
  local dir=$1
  if [[ -L $dir || (-e $dir && ! -d $dir) ]]; then fail "$dir is not a folder"; fi
  if [[ ! -d $dir ]]; then
    install -d -o root -g "$group" -m 0750 "$dir"
  elif [[ $(stat -c %U "$dir") == root ]]; then # la nuestra, o la que dejó un uninstall
    chown -h "root:$group" "$dir"
    chmod 0750 "$dir"
  else
    fail "$dir belongs to $(stat -c %U:%G "$dir"), not to root"
  fi
}
# Tras un uninstall sin --purge, lo que quedó es de root: vuelve a sus dueños (sin seguir symlinks
# ni salir del disco; los hardlinks ya se han mirado, y de un usuario recién creado no corre nada).
# Lo que ya tiene otro dueño no se toca: sería un error de antes, no algo que arreglar a ciegas.
adopt() { # carpeta, usuario, grupo, modo; si es de root, se la da con lo que tiene dentro
  local dir=$1 owner=$2 grp=$3 mode=$4
  if [[ -L $dir || (-e $dir && ! -d $dir) ]]; then fail "$dir is not a folder"; fi
  if [[ ! -d $dir ]]; then
    install -d -o "$owner" -g "$grp" -m "$mode" "$dir"
  elif [[ $(stat -c %U "$dir") == root ]]; then
    # -depth: la carpeta, la última. Si se corta a medias sigue siendo de root, y la próxima
    # instalación acaba lo que falte.
    find "$dir" -xdev -depth -user root -exec chown -h "$owner:$grp" {} +
    chmod "$mode" "$dir"
    echo "gave $dir back to $owner"
  elif [[ $(stat -c %U:%G "$dir") != "$owner:$grp" ]]; then
    fail "$dir belongs to $(stat -c %U:%G "$dir"), not $owner:$grp"
  fi
}
install -d -m 0755 /var/lib
own "$state"
own "$state/outbox"
adopt "$state/live" "$live_user" "$group" 0750
adopt "$state/seen" "$fetch_user" "$group" 0750
adopt "$state/state" "$notify_user" "$notify_user" 0700
adopt "$state/outbox/alarms" "$live_user" "$group" 0750
# Las credenciales: de root, solo las lee systemd (LoadCredential=). Una URL vacía es "sin ping", y
# una cuenta de correo vacía, "sin correo": tienen que estar, o la unidad no arrancaría;
# el token no se crea: sin él, el repartidor no arranca (deploy-alarms.sh telegram-token).
install -d -m 0700 "$etc_alarms"
install -d -m 0750 -g "$notify_user" "$etc_notify"
for f in "$etc_alarms/healthcheck-url" "$etc_notify/healthcheck-url" "$etc_notify/email"; do
  [[ -e $f ]] || install -m 0600 /dev/null "$f"
done
# El repartidor lee routes.json él mismo (no es una credencial): tras un uninstall quedó de root.
if [[ -f $etc_notify/routes.json ]]; then chgrp "$notify_user" "$etc_notify/routes.json"; fi

# El código, en $base/<commit>, vía .new-<commit> y un rename: o entero o nada.
install -d -m 0755 "$base" "$configs"
install -d -m 0700 "$pip_cache"
compare_code() { # carpeta del commit instalado
  local f
  for f in "${scripts[@]}" "${units_installed[@]}"; do
    cmp -s "$code/$f" "$1/$f" || fail "$1/$f differs from the commit"
  done
  for f in "${notify_scripts[@]}"; do
    cmp -s "$src/server/cayi-notify/scripts/$f" "$1/notify/$f" || fail "$1/notify/$f differs"
  done
  for f in requirements.txt manifest.txt; do
    cmp -s "$build/$f" "$1/$f" || fail "$1/$f differs from what the PC built"
  done
  cmp -s "$build/cayi-notify" "$1/bin/cayi-notify" || fail "$1/bin/cayi-notify differs"
}
venv_hash=$(sha256sum < "$build/requirements.txt" | cut -c 1-16)
if [[ -e $base/$commit ]]; then
  compare_code "$base/$commit"
  echo "$base/$commit already there and identical"
else
  new=$base/.new-$commit
  rm -rf "$new"
  install -d -m 0755 "$new" "$new/notify" "$new/bin"
  for f in "${scripts[@]}"; do install -m 0755 "$code/$f" "$new/$f"; done
  for f in "${units_installed[@]}"; do install -m 0644 "$code/$f" "$new/$f"; done
  for f in "${notify_scripts[@]}"; do
    install -m 0755 "$src/server/cayi-notify/scripts/$f" "$new/notify/$f"
  done
  install -m 0755 "$build/cayi-notify" "$new/bin/cayi-notify"
  install -m 0644 "$build/requirements.txt" "$build/manifest.txt" "$new/"
  echo "$venv_hash" > "$new/venv-hash"
  # El venv de este commit, de cero: lo de PyPI y la rueda de cayiforge en un solo `pip install`,
  # cada rueda con su sha256 y sin compilar nada (--only-binary): instalar una rueda es copiar
  # archivos. Pero el intérprete del venv, al arrancar, ejecuta los `*.pth` de site-packages y su
  # sitecustomize, y -I no lo evita: como root y con red solo arranca una vez, vacío (con el pip
  # del python3-venv de Debian), y pip se quita borrando sus archivos, sin volver a arrancarlo.
  # Las ruedas bajadas quedan en la caché de pip, una por requirements.txt, para la siguiente.
  echo "building the venv (the wheels come from PyPI, or from $pip_cache/$venv_hash)"
  /usr/bin/python3 -I -m venv "$new/venv"
  printf '%s --hash=sha256:%s\n' "$build/$wheel" "$(cut -c 1-64 "$build/cayiforge.sha256")" \
    | cat "$build/requirements.txt" - > "$new/venv-requirements.txt"
  env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin "$new/venv/bin/python" -I -m pip install \
    --cache-dir "$pip_cache/$venv_hash" --disable-pip-version-check --no-input \
    --require-hashes --only-binary :all: --no-deps -r "$new/venv-requirements.txt" > /dev/null
  remove_pip "$new/venv" || fail "cannot remove pip from $new/venv"
  startup_hooks "$new/venv" || fail "not installing $commit (nothing switched)"
  mv -T "$new" "$base/$commit"
  echo "copied to $base/$commit (venv $(du -sh "$base/$commit/venv" | cut -f 1))"
fi
# También si ya estaba: nada se activa con un venv que corre código al arrancar.
startup_hooks "$base/$commit/venv" || fail "not switching to $commit (nothing switched)"
# Su binario arranca aquí: como su usuario, nunca como root, que no necesita correr sus crates.
as_user "$notify_user" "$base/$commit/bin/cayi-notify" --version > /dev/null \
  || fail "the cayi-notify binary does not run here (nothing switched)"
# Los configs de las alarmas, del mismo commit.
if [[ -e $configs/$commit ]]; then
  for f in "$src"/configs/alarms/*.toml; do
    cmp -s "$f" "$configs/$commit/${f##*/}" || fail "$configs/$commit/${f##*/} differs"
  done
else
  rm -rf "$configs/.new-$commit"
  install -d -m 0755 "$configs/.new-$commit"
  install -m 0644 "$src"/configs/alarms/*.toml "$configs/.new-$commit/"
  mv -T "$configs/.new-$commit" "$configs/$commit"
fi
# Las unidades, con las rutas de este commit (current aún no apunta a él).
check_units=$(mktemp -d)
for u in "${units_installed[@]}"; do
  sed -e "s|$base/current/|$base/$commit/|g" -e "s|$configs/current/|$configs/$commit/|g" \
    "$base/$commit/$u" > "$check_units/$u"
done
# Sin --recursive-errors= sale con 0 aunque avise de una línea que systemd va a ignorar.
systemd-analyze verify --recursive-errors=no "${units_installed[@]/#/$check_units/}" \
  || fail "systemd-analyze refuses the units, or does not know --recursive-errors= (above)." \
    "Nothing switched"
rm -rf "$check_units"
echo "ok: units verify, without a line that systemd would ignore"

echo "== 3. Switch to $commit"
previous=$(readlink "$base/current" || true)
previous_configs=$(readlink "$configs/current" || true)
declare -A was
for u in "${timers[@]}" cayi-notify.service; do
  was[$u]=$(systemctl is-enabled "$u" 2> /dev/null || true)
done
notify_was_active=$(systemctl is-active cayi-notify.service 2> /dev/null || true)
backup=$(mktemp -d)
if [[ -f $jails_record ]]; then cp -p "$jails_record" "$backup/jails-checked"; fi
declare -A had=()
for u in "${units_installed[@]}"; do
  if [[ -f $units/$u ]]; then
    cp -p "$units/$u" "$backup/$u"
    had[$u]=1
  fi
done

# Desde aquí, si algo falla (o se corta la conexión), lo anterior vuelve tal cual. La vuelta
# atrás intenta todos sus pasos aunque falle alguno.
rollback() {
  local lost=()
  trap - ERR INT TERM HUP EXIT
  set +e
  echo "install: rolling back" >&2
  systemctl stop "${timers[@]}" cayi-notify.service > /dev/null 2>&1
  if [[ -n $previous ]]; then
    ln -sfn "$previous" "$base/.current-rollback" && mv -T "$base/.current-rollback" "$base/current"
    if [[ -n $previous_configs ]]; then
      ln -sfn "$previous_configs" "$configs/.current-rollback"
      mv -T "$configs/.current-rollback" "$configs/current"
    fi
    for u in "${units_installed[@]}"; do
      if [[ -n ${had[$u]:-} ]]; then
        # Nunca se borra ni se deja a medias una unidad que ya estaba: si no se puede poner la de
        # antes, se queda la que hay y se dice.
        cp -p "$backup/$u" "$units/.$u.new" && mv -T "$units/.$u.new" "$units/$u" || lost+=("$u")
      else
        rm -f "$units/$u"
      fi
    done
    # Lo comprobado de la versión que vuelve sigue valiendo.
    rm -f "$jails_record"
    if [[ -f $backup/jails-checked ]]; then cp -p "$backup/jails-checked" "$jails_record"; fi
    systemctl daemon-reload
    for u in "${timers[@]}" cayi-notify.service; do
      if [[ ${was[$u]} == enabled ]]; then systemctl enable "$u"; else systemctl disable "$u"; fi
    done > /dev/null 2>&1
    for u in "${timers[@]}"; do
      if [[ ${was[$u]} == enabled ]]; then systemctl start "$u"; fi
    done
    if [[ $notify_was_active == active ]]; then systemctl restart cayi-notify.service; fi
    systemctl reset-failed cayi-alarms.service cayi-alarms-fetch.service > /dev/null 2>&1
    if ((${#lost[@]})); then
      echo "install: NOT fully back on $previous: could not restore ${lost[*]} in $units (they" \
        "are in $base/$previous)" >&2
    else
      echo "install: back on $previous; $base/$commit stays for inspection" >&2
    fi
  else
    systemctl disable --now "${timers[@]}" cayi-notify.service > /dev/null 2>&1
    rm -f "${units_installed[@]/#/$units/}" "$base/current" "$configs/current" "$jails_record"
    systemctl daemon-reload
    systemctl reset-failed "${units_installed[@]}" > /dev/null 2>&1
    echo "install: first install undone (users, folders and $base/$commit stay)" >&2
  fi
  for u in "${units_installed[@]}"; do rm -f "$units/.$u.new"; done
  # Lo que deja una comprobación de las jaulas cortada a medias.
  rm -f "$probe_units"/cayi-probe-*.service
  rm -rf /run/cayi-jail.*
  systemctl daemon-reload
  echo "install: save all of this output: it is what says why it failed" >&2
  rm -rf "$backup"
}
# -E lleva la trampa de ERR también a los subshells de `$( … )`: ahí solo se sale, y la vuelta atrás
# la hace una vez el script. La de EXIT, para lo que mata a bash sin ERR (`set -u`); se quita al
# acabar.
trap 'if ((BASH_SUBSHELL)); then exit 1; fi; rollback; exit 1' ERR INT TERM HUP
trap 'rollback; exit 1' EXIT

# Nada corre mientras se conmuta: sin timers, y el ciclo en marcha, si lo hay, acaba (hasta su
# TimeoutStartSec, 5 min). Si no acaba, no se conmuta: la vuelta atrás devuelve los timers.
systemctl stop "${timers[@]}" > /dev/null 2>&1 || true
wait_idle 330
for u in "${units_installed[@]}"; do
  install -m 0644 "$base/$commit/$u" "$units/.$u.new"
  mv -T "$units/.$u.new" "$units/$u"
done
ln -sfn "$commit" "$base/.current-new"
mv -T "$base/.current-new" "$base/current"
ln -sfn "$commit" "$configs/.current-new"
mv -T "$configs/.current-new" "$configs/current"
systemctl daemon-reload

echo "== 4. Test cycle (fetch and live, as the timer does), measured"
# Lo que dice cómo fue es live/last-cycle, que deja el propio ciclo (record-cycle.sh): una unidad
# oneshot que acaba bien se descarga, y systemctl show ya no tiene sus datos.
# Solo vale un ciclo que empezó después de pedirlo (cycle_outcome): nunca uno que ya corría.
test_cycle() {
  local start_ns
  systemctl reset-failed cayi-alarms.service cayi-alarms-fetch.service > /dev/null 2>&1 || true
  cycle_since=$(date +%s)
  start_ns=$(date +%s%N)
  systemctl start cayi-alarms.service || true
  cycle_ms=$((($(date +%s%N) - start_ns) / 1000000))
  read -r cycle_result cycle_status peak at_max \
    <<< "$(cycle_outcome "$(last_cycle "$state" "$live_user" || true)" "$cycle_since")"
}
test_cycle
# Un par nuevo no tiene velas aún: el primer ciclo le pide a fetch.sh la ventana entera (want/)
# y sale ciego (3); el segundo ya las ve.
if [[ $cycle_status == 3 ]]; then
  echo "first cycle blind (a new pair has no candles yet): one more"
  test_cycle
fi
cycle_said=$(journalctl -u cayi-alarms-fetch.service -u cayi-alarms.service \
  --since "@$cycle_since" --no-pager -o cat || true)
printf '%s\n' "$cycle_said"
if [[ $cycle_result != success ]]; then
  echo "install: the test cycle failed ($cycle_result, exit $cycle_status)" >&2
  jail_hint "$cycle_status" "$cycle_said" >&2
  # Ciego: no le llegan velas. ¿Lo corta la jaula o está caído algo de fuera?
  if [[ $cycle_status == 3 ]]; then check_jails || true; fi
  false # dispara la vuelta atrás
fi
fetch_done=$(journalctl -u cayi-alarms-fetch.service --since "@$cycle_since" --no-pager -o cat \
  | grep '^fetch: done in ' | tail -n 1 || true)
fetch_s=$(sed -n 's/^fetch: done in \([0-9]*\) s.*$/\1/p' <<< "$fetch_done")
# LoadCredential= (el contenedor de prueba no pudo comprobarlo): el fetch tiene que ver su
# credencial, aunque esté vacía; si no, nada se activa.
fetch_credential=$(credential_state "$fetch_done" healthcheck-url)
if [[ $fetch_credential == missing ]]; then
  echo "install: LoadCredential= does not work here: the fetch does not see its healthcheck-url" \
    "credential (${fetch_done:-no line from fetch.sh})" >&2
  false
fi
echo "ok: LoadCredential= works: the fetch sees its healthcheck-url credential ($fetch_credential)"
for f in "$etc_alarms/healthcheck-url" "$etc_notify/healthcheck-url" "$etc_notify/telegram-token" \
  "$etc_notify/email"; do
  if [[ -e $f ]]; then
    who=$(readers "$f" "$live_user" "$fetch_user" "$notify_user")
    if [[ -n $who ]]; then
      echo "install: $who can read $f; only systemd should" >&2
      false
    fi
  fi
done
echo "ok: no service user reads the credentials in $etc_alarms or $etc_notify (only systemd)"
high=$(systemctl show -p MemoryHigh --value cayi-alarms.service)
max=$(systemctl show -p MemoryMax --value cayi-alarms.service)
if [[ ! $high =~ ^[0-9]+$ || ! $max =~ ^[0-9]+$ ]]; then
  echo "install: cayi-alarms.service has MemoryHigh '$high' and MemoryMax '$max', not its" \
    "ceilings (a drop-in?)" >&2
  false
fi
echo "measured: fetch and cycle $((cycle_ms / 1000)).$(((cycle_ms / 100) % 10)) s (fetch" \
  "${fetch_s:-?} s), memory peak $((peak / 1048576)) MiB with the venv's cache (MemoryHigh" \
  "$((high / 1048576)) MiB, MemoryMax $((max / 1048576)) MiB), $at_max times at MemoryMax"
# El techo es MemoryMax: llegar a él (o el OOM, que ya falla arriba) es no caber. memory.peak
# llega a MemoryHigh sin que falte nada: cuenta la caché de las bibliotecas, que se recupera
# antes de frenar (medido en el contenedor: 178-450 MiB de pico con 330-350 MiB de RSS).
if ((peak == 0)); then
  echo "WARNING: no memory peak measured (no memory.peak in its cgroup)" >&2
elif ((at_max > 0)); then
  echo "install: the cycle reached MemoryMax: not enabling the timer" \
    "(docs/servidor.md, \"Las alarmas\", what to do)" >&2
  false
fi
if ((cycle_ms >= max_cycle_s * 1000)); then
  echo "install: fetch and cycle take more than $max_cycle_s s: not enabling the timer" \
    "(docs/servidor.md, \"Las alarmas\", what to do)" >&2
  false
fi

echo "== 5. The jails, from inside"
# Cuenta como fallo que algo no se cumpla, que no se haya podido comprobar y que no contesten
# Hyperliquid o el DNS (basta con repetir la instalación). Si no contesta Telegram, Healthchecks o
# el correo, ni siquiera sin la jaula, se sigue: queda apuntado, y `status` lo dice hasta que se compruebe.
jails=0
check_jails || jails=$?
case $jails in
  0) ;;
  3) echo "WARNING: installing anyway; status says so until it is checked" >&2 ;;
  2)
    echo "install: not enabling anything: something outside is down; install again later" >&2
    false
    ;;
  *)
    echo "install: not enabling anything: the jails are not as they should (above)" >&2
    false
    ;;
esac

echo "== 6. Timers"
systemctl enable --now "${timers[@]}"
systemctl list-timers "${timers[@]}" --no-pager

echo "== 7. The dispatcher (cayi-notify)"
missing=()
[[ -s $etc_notify/telegram-token ]] || missing+=("the bot token (deploy-alarms.sh telegram-token)")
[[ -s $etc_notify/routes.json ]] || missing+=("routes.json (deploy-alarms.sh routes)")
if ((${#missing[@]})); then
  systemctl disable --now cayi-notify.service > /dev/null 2>&1 || true
  printf 'not started yet, it waits for: %s\n' "${missing[@]}"
  echo "its credentials are checked when it starts (deploy-alarms.sh telegram-token or routes)"
else
  systemctl enable cayi-notify.service
  notify_since=$(date +%s)
  systemctl restart cayi-notify.service
  sleep 5
  restarts=$(systemctl show -p NRestarts --value cayi-notify.service)
  if ! systemctl is-active --quiet cayi-notify.service || ((restarts > 0)); then
    journalctl -u cayi-notify.service -n 20 --no-pager >&2 || true
    echo "install: cayi-notify does not stay up" >&2
    false
  fi
  journalctl -u cayi-notify.service -n 3 --no-pager -o cat || true
  echo "ok: cayi-notify active"
  notify_credentials "$notify_since" "$live_user" "$fetch_user" || false
  # Si Telegram acepta el token es de la configuración, no del código: se dice, sin volver atrás.
  notify_first_cycle "$notify_since" || echo "WARNING: fix the bot token or routes.json" \
    "(deploy-alarms.sh telegram-token, routes), then deploy-alarms.sh test" >&2
  if [[ -s $etc_notify/email ]]; then
    notify_email "$notify_since" || echo "WARNING: Telegram goes on without email" \
      "(deploy-alarms.sh email-credentials, or email-off)" >&2
  fi
fi
if [[ ! -s $etc_alarms/healthcheck-url ]]; then
  echo "no Healthchecks URL for the live alarms yet (deploy-alarms.sh healthcheck alarms)"
fi
if [[ ! -s $etc_notify/healthcheck-url ]]; then
  echo "no Healthchecks URL for cayi-notify yet (deploy-alarms.sh healthcheck notify)"
fi
trap - ERR INT TERM HUP EXIT
rm -rf "$backup"

echo "== 8. Old versions (kept: current and the previous one)"
keep=("$commit" "${previous:-}")
keep_caches=()
for d in "$base"/*/; do
  d=${d%/}
  name=${d##*/}
  [[ $name =~ ^[0-9a-f]{40}$ ]] || continue
  if [[ $name == "$commit" || $name == "${previous:-}" ]]; then
    keep_caches+=("$(< "$d/venv-hash")")
  else
    rm -rf "$d"
    echo "removed $d"
  fi
done
for d in "$configs"/*/; do
  d=${d%/}
  name=${d##*/}
  if [[ $name =~ ^[0-9a-f]{40}$ && $name != "$commit" && $name != "${previous_configs:-}" ]]; then
    rm -rf "$d"
  fi
done
for d in "$pip_cache"/*/; do
  d=${d%/}
  name=${d##*/}
  if [[ ! " ${keep_caches[*]} " == *" $name "* ]]; then
    rm -rf "$d"
    echo "removed $d"
  fi
done
rm -rf "$base"/.new-* "$configs"/.new-*
echo "kept: ${keep[*]}; disk: $(du -sh "$base" | cut -f 1) in $base"
as_user "$live_user" du -sh "$state/live" "$state/seen" "$state/outbox" || true
echo "installed $commit"
jails_report || true
