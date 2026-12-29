#!/usr/bin/env bash
# Instala o actualiza los grabadores de Hyperliquid (velas y mark) en el servidor, cada uno con su unidad
# y su usuario (docs/servidor.md, "Los grabadores de north"). Corre como root; lo lanza
# scripts/deploy-recorders.sh desde el PC con lo de un commit de origin/main ya extraído en un temporal,
# más el binario que construyó el PC (build/cayi-recorder, con su sha256).
#
#   install.sh <commit> <directorio extraído>
#
# Primero comprueba sin tocar nada; luego añade lo que falte (usuarios, carpetas y el código en
# /opt/cayi-recorder/<commit>), pone las unidades y `current`, prueba las jaulas desde dentro, hace una
# pasada de velas y, lo último, reinicia el mark: hasta entonces sigue grabando el de antes, así que un
# fallo no le cuesta nada. Si algo falla, vuelve a la versión anterior (o lo quita todo, si era la
# primera) y sale con 1. Lo grabado no se toca nunca.
#
# Todo lo que se borra va con ${variable:?}: con una vacía, bash para en vez de borrar otra cosa.
# -E: la trampa de ERR también salta dentro de funciones.
set -Eeuo pipefail
umask 022
# Con la conexión cortada, escribir daría SIGPIPE, que mata bash sin pasar por la vuelta atrás.
# Ignorado, la escritura falla con EPIPE: un error más, que la dispara.
trap '' PIPE

code_files=(common.sh install.sh admin.sh uninstall.sh)
shared_files=(checks.sh jails.sh jail-probe.sh)
price_wait=30 # s para el primer precio: conectar son 1 o 2, y con un intento fallido, 22

fail() {
  echo "install: $*" >&2
  exit 1
}

commit=${1:-}
src=${2:-}
[[ $commit =~ ^[0-9a-f]{40}$ ]] || fail "the first argument must be a full commit hash"
[[ $EUID -eq 0 ]] || fail "run it as root"
[[ -d $src ]] || fail "$src is not a directory"
# Root va a ejecutar lo de $src: si algo es de otro, ese otro decide qué ejecuta.
foreign=$(find "$src" ! -user root -print -quit)
[[ -z $foreign ]] || fail "$foreign is not root's: whoever owns it could change what root runs." \
  "Nothing changed"
code=$src/server/cayi-recorder
alarms=$src/server/cayi-alarms
build=$src/build
regular() { [[ -f $1 && ! -L $1 ]] || fail "$1 is missing or not a regular file"; }
for f in "${code_files[@]}"; do regular "$code/$f"; done
for f in "${shared_files[@]}"; do regular "$alarms/$f"; done
for f in cayi-recorder cayi-recorder.sha256; do regular "$build/$f"; done
# shellcheck source=server/cayi-recorder/common.sh
source "$code/common.sh"
for f in "${units_installed[@]}"; do regular "$code/$f"; done

take_lock || fail "another install, uninstall or healthcheck of the recorders is running"

echo "== 1. Checks (nothing changes yet)"
if python_recorders; then
  fail "the old recorders, in Python, are on this server: it is not the one for these. Nothing changed"
fi
for tool in curl gzip openssl stat flock sha256sum runuser systemd-analyze awk getent timeout; do
  command -v "$tool" > /dev/null || fail "$tool is missing"
done
(cd "$build" && sha256sum --check --strict --quiet cayi-recorder.sha256) \
  || fail "the binary is not the one the PC built (sha256)"
# El mark habla por `openssl s_client`: sin esta opción, una línea que empiece por Q lo cortaría.
options=$(openssl s_client -help 2>&1 || true)
[[ $options == *-nocommands* ]] || fail "$(openssl version): its s_client has no -nocommands"
[[ -s /etc/ssl/certs/ca-certificates.crt ]] || fail "there are no CA certificates (ca-certificates)"
for knob in protected_hardlinks protected_symlinks; do
  [[ $(< "/proc/sys/fs/$knob") == 1 ]] || fail "fs.$knob must be 1 (sysctl)"
done
# Tienen cerradas las redes internas: el DNS no puede estar ahí.
for u in "$candles_unit" "$mark_unit"; do
  dns=0
  denied=$(dns_denied "$code/$u") || dns=$?
  ((dns != 2)) || fail "cannot tell whether $u reaches this server's DNS (above). Nothing changed"
  if ((dns == 3)); then
    echo "WARNING: $u cannot use ${denied//$'\n'/, } (in /etc/resolv.conf): it is in a network that" \
      "it denies. It has another DNS; step 4 tries it for real" >&2
    dns=0
  fi
  ((dns == 0)) || fail "the DNS of this server (${denied//$'\n'/, }, in /etc/resolv.conf) is in a" \
    "network that $u denies, so it could not reach anything. Add it to IPAddressAllow= in both units" \
    "of server/cayi-recorder (a reviewed commit). Nothing changed"
done
# La hora de cada precio es la de llegada aquí.
if [[ $(timedatectl show -p NTPSynchronized --value 2> /dev/null || true) != yes ]]; then
  echo "WARNING: the clock is not synchronized (timedatectl): with it more than 1 s off, the hours of" \
    "the mark do not count as covered" >&2
fi
echo "ok: tools, $(openssl version | cut -d ' ' -f 1,2), sha256 of the binary, protected links, a DNS" \
  "its units can reach"
free -m

echo "== 2. Users, folders and code in $base/$commit"
for u in "$candles_user" "$mark_user"; do
  if ! id -u "$u" > /dev/null 2>&1; then
    useradd --system --user-group --home-dir /nonexistent --no-create-home \
      --shell /usr/sbin/nologin "$u"
    echo "created system user $u"
  fi
done
# own y adopt son copia de las de server/cayi-alarms/install.sh (own, con 0755: lo de aquí lo lee
# cualquiera); tests/test_deploy_recorders.py avisa si se separan.
group=root
own() { # carpeta: de root, y del grupo para pasar por ella
  local dir=$1
  if [[ -L $dir || (-e $dir && ! -d $dir) ]]; then fail "$dir is not a folder"; fi
  if [[ ! -d $dir ]]; then
    install -d -o root -g "$group" -m 0755 "$dir"
  elif [[ $(stat -c %U "$dir") == root ]]; then # la nuestra, o la que dejó un uninstall
    chown -h "root:$group" "$dir"
    chmod 0755 "$dir"
  else
    fail "$dir belongs to $(stat -c %U:%G "$dir"), not to root"
  fi
}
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
# Tras un uninstall, lo de dentro quedó de root y vuelve a su dueño. Un hardlink ahí a un archivo de
# root se lo regalaría. Lo que ya es de su dueño no se mira: el mark puede estar sellando, un instante
# con dos nombres.
give() { # usuario, carpeta...
  local owner=$1 dir linked
  shift
  for dir; do
    if [[ -d $state/$dir && ! -L $state/$dir && $(stat -c %U "$state/$dir") == root ]]; then
      linked=$(find "$state/$dir" -xdev -type f -links +1 -print)
      [[ -z $linked ]] || fail "files with more than one hard link, not touching them:"$'\n'"$linked"
    fi
    adopt "$state/$dir" "$owner" "$owner" 0755
  done
}
give "$candles_user" "${candles_dirs[@]}"
give "$mark_user" "${mark_dirs[@]}"
# Las URL de los checks: de root, solo las lee systemd (LoadCredential=). Tienen que estar, o las
# unidades no arrancarían; vacía es "sin ping".
install -d -m 0700 "$etc"
for f in "${secrets[@]}"; do
  [[ -e $f ]] || install -m 0600 /dev/null "$f"
done

# El código, en $base/<commit>, vía .new-<commit> y un rename: o entero o nada. El binario, en la
# propia carpeta: el mark saca de su nombre el commit que apunta en cada `start`.
install -d -m 0755 "$base"
if [[ -e $base/$commit ]]; then
  for f in "${code_files[@]}" "${units_installed[@]}"; do
    cmp -s "$code/$f" "$base/$commit/$f" || fail "$base/$commit/$f differs from the commit"
  done
  for f in "${shared_files[@]}"; do
    cmp -s "$alarms/$f" "$base/$commit/$f" || fail "$base/$commit/$f differs from the commit"
  done
  cmp -s "$build/cayi-recorder" "$base/$commit/cayi-recorder" \
    || fail "$base/$commit/cayi-recorder differs from what the PC built"
  echo "$base/$commit already there and identical"
else
  new=${base:?}/.new-${commit:?}
  rm -rf "${new:?}"
  install -d -m 0755 "$new"
  for f in "${code_files[@]}"; do install -m 0755 "$code/$f" "$new/$f"; done
  for f in "${shared_files[@]}"; do install -m 0755 "$alarms/$f" "$new/$f"; done
  for f in "${units_installed[@]}"; do install -m 0644 "$code/$f" "$new/$f"; done
  install -m 0755 "$build/cayi-recorder" "$new/cayi-recorder"
  mv -T "$new" "$base/$commit"
  echo "copied to $base/$commit"
fi
# Arranca aquí, y como su usuario: root no necesita correr sus crates.
as_user "$mark_user" "$base/$commit/cayi-recorder" --version \
  || fail "the binary does not run here (nothing switched)"
# Las unidades, con las rutas de este commit (current aún no apunta a él).
check_units=$(mktemp -d)
for u in "${units_installed[@]}"; do
  sed "s|$base/current/|$base/$commit/|g" "$base/$commit/$u" > "$check_units/$u"
done
# Sin --recursive-errors= sale con 0 aunque avise de una línea que systemd va a ignorar.
systemd-analyze verify --recursive-errors=no "${units_installed[@]/#/$check_units/}" \
  || fail "systemd-analyze refuses the units, or does not know --recursive-errors= (above)." \
    "Nothing switched"
rm -rf "${check_units:?}"
echo "ok: the binary runs here, and the units verify, without a line that systemd would ignore"

echo "== 3. Switch to $commit (the mark recorder that is running goes on, until step 6)"
previous=$(readlink "$base/current" || true)
timer_was=$(systemctl is-enabled "$timer_unit" 2> /dev/null || true)
mark_was=$(systemctl is-enabled "$mark_unit" 2> /dev/null || true)
mark_was_active=$(systemctl is-active "$mark_unit" 2> /dev/null || true)
mark_touched=0
backup=$(mktemp -d)
if [[ -f $jails_record ]]; then cp -p "$jails_record" "$backup/jails-checked"; fi
declare -A had=()
for u in "${units_installed[@]}"; do
  if [[ -f $units/$u ]]; then
    cp -p "$units/$u" "$backup/$u"
    had[$u]=1
  fi
done

# Desde aquí, si algo falla (o se corta la conexión), lo anterior vuelve tal cual. La vuelta atrás
# intenta todos sus pasos aunque falle alguno, y corre una sola vez.
rollback() {
  local lost=()
  trap - ERR INT TERM HUP EXIT
  set +e
  echo "install: rolling back" >&2
  systemctl stop "$timer_unit" "$candles_unit" > /dev/null 2>&1
  if [[ -n $previous ]]; then
    ln -sfn "$previous" "$base/.current-rollback" && mv -T "$base/.current-rollback" "$base/current"
    for u in "${units_installed[@]}"; do
      if [[ -n ${had[$u]:-} ]]; then
        # Nunca se borra ni se deja a medias una unidad que ya estaba: si no se puede poner la de
        # antes, se queda la que hay y se dice.
        cp -p "$backup/$u" "$units/.$u.new" && mv -T "$units/.$u.new" "$units/$u" || lost+=("$u")
      else
        rm -f -- "${units:?}/${u:?}"
      fi
    done
    # Lo comprobado de la versión que vuelve sigue valiendo.
    rm -f -- "${jails_record:?}"
    if [[ -f $backup/jails-checked ]]; then cp -p "$backup/jails-checked" "$jails_record"; fi
    systemctl daemon-reload
    if [[ $timer_was == enabled ]]; then
      systemctl enable --now "$timer_unit"
    else
      systemctl disable "$timer_unit"
    fi > /dev/null 2>&1
    if [[ $mark_was != enabled ]]; then systemctl disable "$mark_unit" > /dev/null 2>&1; fi
    systemctl reset-failed "$candles_unit" "$mark_unit" > /dev/null 2>&1
    if ((!mark_touched)); then
      echo "install: the mark recorder was not touched ($mark_was_active, as before)" >&2
    # También si estaba relanzándose (`activating`): systemd lo habría seguido intentando.
    elif [[ $mark_was == enabled || $mark_was_active == active ]]; then
      restart_mark "$price_wait" >&2 \
        || lost+=("the mark recorder: IT IS NOT RECORDING (deploy-recorders.sh status)")
    else
      systemctl stop "$mark_unit" > /dev/null 2>&1
    fi
    if ((${#lost[@]})); then
      printf 'install: NOT fully back on %s. Not restored:\n' "$previous" >&2
      printf '  %s\n' "${lost[@]}" >&2
    else
      echo "install: back on $previous; $base/$commit stays for inspection" >&2
    fi
  else
    systemctl disable --now "$timer_unit" "$mark_unit" > /dev/null 2>&1
    for u in "${units_installed[@]}"; do rm -f -- "${units:?}/${u:?}"; done
    rm -f -- "${base:?}/current" "${jails_record:?}"
    systemctl daemon-reload
    systemctl reset-failed "${units_installed[@]}" > /dev/null 2>&1
    echo "install: first install undone (users, what was recorded and $base/$commit stay)" >&2
  fi
  for u in "${units_installed[@]}"; do rm -f -- "${units:?}/.${u:?}.new"; done
  # Lo que deja una comprobación de las jaulas cortada a medias: solo la de este proceso, que las
  # alarmas pueden estar haciendo la suya.
  rm -f -- "${probe_units:?}/cayi-probe-$$-"*.service
  if [[ ${open_dir:-} == /run/cayi-jail.* ]]; then rm -rf -- "${open_dir:?}"; fi
  systemctl daemon-reload
  echo "install: save all of this output: it is what says why it failed" >&2
  rm -rf "${backup:?}"
}
# -E lleva la trampa de ERR también a los subshells de `$( … )`: ahí solo se sale, y la vuelta atrás
# la hace una vez el script. La de EXIT, para lo que mata a bash sin ERR (`set -u`).
trap 'if ((BASH_SUBSHELL)); then exit 1; fi; rollback; exit 1' ERR INT TERM HUP
trap 'rollback; exit 1' EXIT

# Las velas, paradas. Una pasada cortada a medias no pierde nada: la siguiente lo pide otra vez.
systemctl stop "$timer_unit" "$candles_unit" > /dev/null 2>&1 || true
for u in "${units_installed[@]}"; do
  install -m 0644 "$base/$commit/$u" "$units/.$u.new"
  mv -T "$units/.$u.new" "$units/$u"
done
ln -sfn "$commit" "$base/.current-new"
mv -T "$base/.current-new" "$base/current"
systemctl daemon-reload

echo "== 4. The jails, from inside"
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

echo "== 5. A pass of the candles, as the timer does"
test_pass || false
systemctl enable --now "$timer_unit"
systemctl list-timers "$timer_unit" --no-pager

echo "== 6. The mark"
mark_touched=1
systemctl enable "$mark_unit"
restart_mark "$price_wait" || false
if said=$(journalctl -u "$mark_unit" --since "@$mark_since" --no-pager -o cat | grep -E 'cannot (seal|link)'); then
  # No se pierde: queda en marks-tmp/. Puede venir de antes, así que no tumba lo que quizá lo arregle.
  printf 'WARNING: the mark is recorded, but it cannot be sealed:\n%s\n' "$said" >&2
fi
peak=$(systemctl show -p MemoryPeak --value "$mark_unit" || true)
if [[ $peak =~ ^[0-9]{1,15}$ ]]; then
  echo "measured: the mark recorder, $((peak / 1048576)) MiB of memory at most so far"
fi
trap - ERR INT TERM HUP EXIT
rm -rf "${backup:?}"

echo "== 7. Old versions (kept: current and the previous one)"
for d in "$base"/*/; do
  d=${d%/}
  name=${d##*/}
  # Repetir la misma no dice cuál era la anterior: entonces no se borra ninguna.
  if [[ $name =~ ^[0-9a-f]{40}$ && ${previous:-} != "$commit" && $name != "$commit" \
    && $name != "${previous:-}" ]]; then
    rm -rf "${base:?}/${name:?}"
    echo "removed $d"
  fi
done
rm -rf "${base:?}"/.new-*
for f in "${secrets[@]}"; do
  if [[ ! -s $f ]]; then
    name=${f##*/}
    echo "no Healthchecks URL yet for ${name%-healthcheck-url} (deploy-recorders.sh healthcheck" \
      "${name%-healthcheck-url})"
  fi
done
recorder_jails_report || true
echo "installed $commit"
