#!/usr/bin/env bash
# Deja un servidor Debian 13 listo para instalar las alarmas (docs/servidor.md, "Puesta a punto de
# un servidor nuevo (Debian 13)"): python3-venv, la swap en zram, el reinicio automático, sshd más
# cerrado y nada escuchando en el 25. Corre como root; lo lanza scripts/deploy-host.sh desde el PC
# con lo de un commit de origin/main ya extraído en un temporal.
#
#   setup.sh check                        # mira y dice, sin cambiar nada
#   setup.sh apply [--reboot-at HH:MM]    # mira, hace lo que falte y vuelve a mirar
#   setup.sh confirm                      # desde una conexión nueva: el cambio de sshd se queda
#
# Repetirlo no cambia lo que ya está, y acaba lo que falte. Ante la duda no toca nada y lo dice.
# Cada cosa sale como `ok`, `TODO` (lo hace apply), `BY HAND` (no lo hace él, y por qué) o `NOT
# CHECKED` (no ha podido mirarlo, que nunca es un ok).
#
# Sale con 0 si todo está bien (la hora del reinicio no cuenta: la elige Cayi), 1 si queda algo, 2
# si se niega a empezar, 10 si solo falta confirmar sshd desde una conexión nueva y 11 si esa
# conexión no ha podido confirmarlo.
#
# sshd es lo último, y no puede dejar a nadie fuera: antes de tocarlo queda programado que a los 5
# minutos todo vuelva a como estaba (sshd-undo.sh), y eso solo lo quita `confirm`.
#
# Sin `set -e`: cada orden que cambia algo se comprueba en su sitio, y si una cosa falla, las demás
# siguen. Con la conexión cortada también: escribir falla sin más (PIPE), apt y dpkg escriben en un
# archivo y no en la conexión, y sshd ya no se toca.
set -uo pipefail
umask 022
trap '' PIPE
export LC_ALL=C DEBIAN_FRONTEND=noninteractive
unset LANGUAGE

sshd=/usr/sbin/sshd
sshd_main=/etc/ssh/sshd_config
sshd_conf=/etc/ssh/sshd_config.d/00-hardening.conf
sshd_wanted=("AuthenticationMethods publickey" "PubkeyAuthOptions touch-required"
  "AuthorizedKeysFile .ssh/authorized_keys" "X11Forwarding no")
# Lo que ya tiene que estar: sin esto, lo de arriba no se toca.
sshd_base=("pubkeyauthentication yes" "passwordauthentication no"
  "kbdinteractiveauthentication no" "permitrootlogin prohibit-password")
sshd_before=${sshd_conf%/*}/.00-hardening.conf.before # sin acabar en .conf: sshd no la lee
logins=(root ops) # los que entran por ssh
store=/var/lib/cayi-host
undo=$store/sshd-undo # existe mientras un cambio de sshd espera a que lo confirmen
undo_after=300        # el OnActiveSec= de cayi-sshd-undo.timer
units=/etc/systemd/system
zram_conf=/etc/systemd/zram-generator.conf
journal_conf=/etc/systemd/journald.conf.d/90-cayi.conf
packages=(python3-venv systemd-zram-generator)
log=/var/log/cayi-host-setup.log
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
files=(setup.sh sshd-undo.sh zram-generator.conf journald-cayi.conf cayi-host-reboot.service
  cayi-host-reboot.timer
  cayi-sshd-undo.service cayi-sshd-undo.timer)

refuse() {
  echo "setup: $*. Nothing changed" >&2
  exit 2
}

declare -A st=() # cómo está cada cosa: ok, todo, hand, unknown, wait
pending=0
keys_changed=0
ok() { st[$1]=ok; echo "ok: ${*:2}"; }
todo() { st[$1]=todo; pending=1; echo "TODO: ${*:2}"; }
hand() { st[$1]=hand; pending=1; echo "BY HAND: ${*:2}"; }
unknown() { st[$1]=unknown; pending=1; echo "NOT CHECKED: ${*:2}"; }
failed() { echo "FAILED: $*"; }

# Pone un archivo de root de una vez: o entero o el de antes. El contenido, por la entrada.
put_file() { # destino
  local next=${1%/*}/.${1##*/}.new
  cat > "$next" && chmod 0644 "$next" && mv -T "$next" "$1" && return
  rm -f "$next"
  return 1
}

# --- Paquetes -------------------------------------------------------------------------------------

# apt sin preguntas, sin quitar nada que no se le pida, dejando la configuración que ya hay y
# esperando a que unattended-upgrades suelte el candado. Escribe en $log: si se corta la conexión, no
# deja a dpkg a medias.
apt_run() {
  echo "== $(date -u '+%F %T') UTC: apt-get $*" >> "$log"
  apt-get -y -o DPkg::Lock::Timeout=900 -o Dpkg::Options::=--force-confdef \
    -o Dpkg::Options::=--force-confold "$@" >> "$log" 2>&1 < /dev/null 9>&-
}
apt_failed() { # qué
  failed "$1. The end of $log:"
  tail -n 8 "$log"
}
# La espera de arriba no vale para el candado de las listas (el de `update`).
apt_update() {
  local try before
  for try in {1..60}; do
    before=$(stat -c %s "$log" 2> /dev/null || echo 0)
    if apt_run update --error-on=any; then return 0; fi
    tail -c "+$((before + 1))" "$log" | grep -q 'Could not get lock' || return 1
    if ((try == 1)); then echo "waiting for another apt to finish"; fi
    sleep 15
  done
  return 1
}
installed() { # paquete: 0 sí, 1 no, 2 no se sabe
  local said rc=0
  said=$(dpkg-query -W -f '${db:Status-Status}' "$1" 2> /dev/null) || rc=$?
  if ((rc > 1)); then return 2; fi
  [[ $said == installed ]]
}
look_packages() {
  local p rc missing=()
  for p in "${packages[@]}"; do
    rc=0
    installed "$p" || rc=$?
    if ((rc == 2)); then
      unknown packages "packages: dpkg does not say whether $p is installed"
      return
    fi
    if ((rc == 1)); then missing+=("$p"); fi
  done
  if ((${#missing[@]})); then
    todo packages "packages: install ${missing[*]}"
  elif ! /usr/bin/python3 -I -c 'import ensurepip, venv' 2> /dev/null; then
    unknown packages "packages: ${packages[*]} are installed, but python3 cannot make a venv"
  else
    ok packages "packages: ${packages[*]}; python3 can make a venv"
  fi
}
do_packages() {
  echo "-- installing ${packages[*]} (a minute or two; it writes to $log)"
  if ! apt_update; then
    apt_failed "apt-get update"
    return 1
  fi
  if ! apt_run install --no-install-recommends --no-remove "${packages[@]}"; then
    apt_failed "apt-get install ${packages[*]}"
    return 1
  fi
}

# --- La swap en zram ------------------------------------------------------------------------------

look_zram() {
  local size total wanted
  if [[ -e $zram_conf ]] && ! cmp -s "$here/zram-generator.conf" "$zram_conf"; then
    hand zram "zram: $zram_conf is there with something else: look at it, it is not overwritten"
    return
  fi
  if [[ ! -r /proc/swaps ]] || ! total=$(awk '$1 == "MemTotal:" {print $2}' /proc/meminfo) \
    || [[ ! $total =~ ^[0-9]+$ ]]; then
    unknown zram "zram: cannot read /proc/swaps or /proc/meminfo"
    return
  fi
  size=$(awk '$1 == "/dev/zram0" {print $3; exit}' /proc/swaps)
  if [[ -z $size || ! -e $zram_conf ]]; then
    todo zram "zram: a quarter of the RAM as compressed swap (${size:-0} KiB now)"
    return
  fi
  # min(ram / 4, 1024 MiB), con margen para el redondeo y la cabecera.
  wanted=$((total / 4 < 1048576 ? total / 4 : 1048576))
  if ((size > wanted * 102 / 100 || size < wanted * 95 / 100)); then
    hand zram "zram: the swap is $((size / 1024)) MiB and should be $((wanted / 1024)): it takes" \
      "its size at the next boot"
  else
    ok zram "zram: /dev/zram0, $((size / 1024)) MiB of swap"
  fi
}
do_zram() {
  local rc=0
  installed systemd-zram-generator || rc=$?
  if ((rc)); then
    failed "zram: systemd-zram-generator is not installed"
    return 1
  fi
  if [[ ! -e $zram_conf ]]; then
    put_file "$zram_conf" < "$here/zram-generator.conf" || {
      failed "zram: cannot write $zram_conf"
      return 1
    }
    echo "-- wrote $zram_conf"
  fi
  if ! systemctl daemon-reload || ! systemctl start dev-zram0.swap; then
    failed "zram: the swap does not start (journalctl -u systemd-zram-setup@zram0.service)"
    return 1
  fi
  echo "-- started the swap"
}

# --- El registro ----------------------------------------------------------------------------------

# Lo que manda de verdad, con todos los archivos de journald juntos: el último valor de cada clave.
journal_differs() { # las claves que no quedan como las nuestras; 2 si no se sabe
  local all key value now
  all=$(systemd-analyze cat-config systemd/journald.conf 2> /dev/null) || return 2
  while IFS='=' read -r key value; do
    now=$(sed -nE "s/^[[:space:]]*${key}[[:space:]]*=[[:space:]]*//p" <<< "$all" | tail -n 1)
    now=${now%"${now##*[![:space:]]}"}
    [[ $now == "$value" ]] || echo "$key=${now:-(default)}"
  done < <(grep -E '^[A-Za-z]+=' "$here/journald-cayi.conf")
}
journal_loaded() { # 0 si journald arrancó con nuestro archivo ya puesto, 1 si no, 2 si no se sabe
  local at since
  at=$(systemctl show -p ActiveEnterTimestamp --value systemd-journald.service) && [[ -n $at ]] \
    && since=$(date -d "$at" +%s) || return 2
  ((since >= $(stat -c %Y "$journal_conf")))
}
look_journal() {
  local differs loaded=0
  if ! differs=$(journal_differs); then
    unknown journal "journal: systemd-analyze does not say how journald is set"
  elif [[ -e $journal_conf ]] && ! cmp -s "$here/journald-cayi.conf" "$journal_conf"; then
    hand journal "journal: $journal_conf is there with something else: look at it, it is not overwritten"
  elif [[ ! -e $journal_conf ]]; then
    todo journal "journal: keep a year of it, up to 4 GB (now ${differs//$'\n'/, })"
  elif [[ -n $differs ]]; then
    hand journal "journal: another file of journald.conf.d wins over ours: ${differs//$'\n'/, }"
  else
    journal_loaded || loaded=$?
    case $loaded in
      0) ok journal "journal: kept for a year, up to 4 GB" ;;
      1) todo journal "journal: restart journald: it has not read our file yet" ;;
      *) unknown journal "journal: systemd does not say since when journald runs" ;;
    esac
  fi
}
do_journal() {
  if ! install -d -m 0755 "${journal_conf%/*}" \
    || ! put_file "$journal_conf" < "$here/journald-cayi.conf"; then
    failed "journal: cannot write $journal_conf"
    return 1
  fi
  echo "-- wrote $journal_conf"
  # Los servicios no pierden su salida: systemd guarda sus descriptores mientras tanto.
  if ! systemctl restart systemd-journald.service; then
    rm -f "$journal_conf"
    systemctl restart systemd-journald.service || true
    failed "journal: journald does not start with it; $journal_conf is out again"
    if ! systemctl is-active --quiet systemd-journald.service; then
      failed "journal: and it does not run without it either: sshd is not touched in this run"
      st[sshd]=held
    fi
    return 1
  fi
  echo "-- restarted journald"
}

# --- El reinicio automático -----------------------------------------------------------------------

reboot_hour() { # la hora del temporizador instalado, o nada
  sed -n 's|^OnCalendar=\*-\*-\* \([0-2][0-9]:[0-5][0-9]\):00 Europe/Madrid$|\1|p' \
    "$units/cayi-host-reboot.timer" 2> /dev/null
}
reboot_timer() { # hora: el temporizador con ella
  sed "s|@REBOOT_AT@|$1|" "$here/cayi-host-reboot.timer"
}
look_reboot() {
  local own now at next
  # El de unattended-upgrades, apagado (de fábrica lo está): iría con la hora del servidor, y serían
  # dos.
  if ! own=$(apt-config dump 2> /dev/null) || [[ $own != *APT::* ]]; then
    unknown reboot "reboot: apt-config does not say whether unattended-upgrades reboots by itself"
    return
  fi
  own=$(sed -n 's/^Unattended-Upgrade::Automatic-Reboot "\(.*\)";$/\1/p' <<< "$own")
  if [[ -n $own && ! ${own,,} =~ ^(false|no|off|0|without|disable)$ ]]; then
    hand reboot "reboot: unattended-upgrades already reboots by itself (Automatic-Reboot \"$own\"" \
      "in /etc/apt/apt.conf.d): remove that line first"
    return
  fi
  now=$(reboot_hour)
  at=${reboot_at:-$now}
  if [[ -z $at ]]; then
    if [[ -e $units/cayi-host-reboot.timer ]]; then
      hand reboot "reboot: $units/cayi-host-reboot.timer has no hour that this script knows:" \
        "set it with --reboot-at HH:MM"
      return
    fi
    st[reboot]='wait'
    echo "MISSING, BUT NOT AN ERROR: no hour for the automatic reboot yet. Cayi chooses it:" \
      "--reboot-at HH:MM (Madrid)"
    return
  fi
  if ! systemd-analyze calendar "*-*-* $at:00 Europe/Madrid" > /dev/null 2>&1; then
    unknown reboot "reboot: systemd-analyze does not accept $at Europe/Madrid (is tzdata there?)"
    return
  fi
  if [[ $(reboot_timer "$at") != "$(cat "$units/cayi-host-reboot.timer" 2> /dev/null)" ]] \
    || ! cmp -s "$here/cayi-host-reboot.service" "$units/cayi-host-reboot.service" \
    || [[ $(systemctl is-enabled cayi-host-reboot.timer 2> /dev/null) != enabled ]] \
    || [[ $(systemctl is-active cayi-host-reboot.timer 2> /dev/null) != active ]]; then
    todo reboot "reboot: at $at in Madrid, only if a new kernel is waiting${now:+ (now $now)}"
    return
  fi
  next=$(systemctl show -p NextElapseUSecRealtime --value cayi-host-reboot.timer 2> /dev/null)
  if [[ -z $next ]]; then
    unknown reboot "reboot: the timer is active, but systemd does not say when it runs next"
  else
    ok reboot "reboot: at $at in Madrid, only if a new kernel is waiting (next look: $next)"
    if [[ -e /run/reboot-required ]]; then
      echo "  note: one is waiting now, so it will reboot at that next look"
    fi
  fi
}
do_reboot() {
  local at=${reboot_at:-$(reboot_hour)}
  # restart y no start: con otra hora, ya estaba en marcha con la de antes.
  if ! put_file "$units/cayi-host-reboot.service" < "$here/cayi-host-reboot.service" \
    || ! reboot_timer "$at" | put_file "$units/cayi-host-reboot.timer" \
    || ! systemctl daemon-reload \
    || ! systemctl enable cayi-host-reboot.timer 2> /dev/null \
    || ! systemctl restart cayi-host-reboot.timer; then
    failed "reboot: cannot put or start cayi-host-reboot.timer"
    return 1
  fi
  echo "-- the server may reboot at $at (Madrid) when a new kernel is waiting"
}

# --- Lo que escucha en el 25 ----------------------------------------------------------------------

# De qué paquetes es lo que escucha en el 25, en `mail`: vacío si no escucha nada. 1 si no se sabe.
mail=()
mail_owner() {
  local out line pid exe owner
  mail=()
  out=$(ss -H -tlnp 'sport = :25' 2> /dev/null) || return 1
  [[ -n $out ]] || return 0
  while read -r line; do
    [[ $line =~ pid=([0-9]+) ]] || return 1
    pid=${BASH_REMATCH[1]}
    exe=$(readlink "/proc/$pid/exe") || return 1
    owner=$(dpkg-query -S "${exe% (deleted)}" 2> /dev/null) || return 1
    mail+=("${owner%%:*}")
  done <<< "$out"
}
# Lo que apt quitaría con exim4, en `gone`. 1, con el porqué en `why`, si se llevaría algo más que
# exim4 y lo que solo él necesita, o si no se sabe.
exim=() gone=() why=
exim_plan() {
  local plan p user users
  exim=() gone=() why=
  mapfile -t exim < <(dpkg-query -W -f '${db:Status-Abbrev} ${Package}\n' 'exim4*' 2> /dev/null \
    | awk '$1 !~ /^.[nc]/ {print $2}')
  if ((${#exim[@]} == 0)) || ! plan=$(apt-get -s purge "${exim[@]}" 2> /dev/null); then
    why="apt does not say what removing it would take"
    return 1
  fi
  if grep -q '^Inst ' <<< "$plan"; then
    why="apt would install something else: $(awk '$1 == "Inst" {print $2}' <<< "$plan" | xargs)"
    return 1
  fi
  mapfile -t gone < <(awk '$1 == "Purg" || $1 == "Remv" {print $2}' <<< "$plan" | sort -u)
  if ((${#gone[@]} == 0)); then
    why="apt does not say what removing it would take"
    return 1
  fi
  for p in "${gone[@]}"; do
    if [[ $p == exim4 || $p == exim4-* ]]; then continue; fi
    # Lo que va con él (bsd-mailx, por ejemplo) vale si nadie lo pidió a mano y nadie que se quede
    # lo usa.
    if [[ $(apt-mark showauto "$p" 2> /dev/null) != "$p" ]]; then
      why="it would also take $p, which was not installed because of exim4"
      return 1
    fi
    if ! users=$(apt-cache rdepends --installed --no-suggests "$p" 2> /dev/null); then
      why="it would also take $p, and apt does not say who uses it"
      return 1
    fi
    while read -r user; do
      user=${user#|}
      if [[ " ${gone[*]} " != *" $user "* ]]; then
        why="it would also take $p, which $user uses"
        return 1
      fi
    done < <(sed -n '3,$p' <<< "$users" 2> /dev/null)
  done
}
exim_daemon() { # 0 si está instalado algún exim4 que escucha, 1 si no, 2 si no se sabe
  local said rc=0
  said=$(dpkg-query -W -f '${db:Status-Abbrev} ${Package}\n' 'exim4-daemon-*' 2> /dev/null) || rc=$?
  if ((rc > 1)); then return 2; fi
  awk '$1 ~ /^.[^nc]/ {found = 1} END {exit !found}' <<< "$said"
}
look_mail() {
  local p rc=0
  if ! mail_owner; then
    unknown mail "port 25: cannot tell what listens there (ss -tlnp 'sport = :25')"
    return
  fi
  if ((${#mail[@]} == 0)); then
    # Instalado y parado, volvería a escuchar al reiniciar.
    exim_daemon || rc=$?
    case $rc in
      1) ok mail "port 25: nothing listens, and exim4 is not installed" ;;
      2) unknown mail "port 25: nothing listens, but dpkg does not say whether exim4 is installed" ;;
      0)
        if exim_plan; then
          todo mail "port 25: nothing listens now, but exim4 is installed: remove ${gone[*]}"
        else
          hand mail "port 25: nothing listens now, but exim4 is installed, and it stays: $why"
        fi
        ;;
    esac
    return
  fi
  for p in "${mail[@]}"; do
    if [[ $p != exim4 && $p != exim4-* ]]; then
      hand mail "port 25: it belongs to $p, not to exim4: look at what it is before removing it"
      return
    fi
  done
  if exim_plan; then
    todo mail "port 25: it is exim4, which nothing of ours uses: remove ${gone[*]}"
  else
    hand mail "port 25: it is exim4, but it stays: $why"
  fi
}
do_mail() {
  # Lo mismo que se simuló, vuelto a simular ahora: los pasos de antes pueden haber cambiado algo.
  exim_plan || {
    failed "port 25: exim4 stays: $why"
    return 1
  }
  apt_run purge "${exim[@]}" || {
    apt_failed "apt-get purge ${exim[*]}"
    return 1
  }
  echo "-- removed ${gone[*]}"
}

# --- sshd -----------------------------------------------------------------------------------------

# Lo que vale en los archivos de sshd para quien entra como `usuario`, en `says`.
declare -A says=()
sshd_says() { # usuario
  local out key value
  says=()
  out=$(timeout 20 "$sshd" -T -C "user=$1" 2> /dev/null) || return 1
  while read -r key value; do says[${key,,}]=$value; done <<< "$out"
  says[permitrootlogin]=${says[permitrootlogin]/without-password/prohibit-password}
  [[ -n ${says[port]:-} ]]
}
# Las líneas de sshd_wanted que aún no valen, en `lines`, y lo que falta de sshd_base, en `reasons`.
lines=() reasons=()
sshd_missing() { # 1 si sshd no lo dice
  local user want key
  lines=() reasons=()
  for user in "${logins[@]}"; do
    sshd_says "$user" || return 1
    for want in "${sshd_wanted[@]}"; do
      key=${want%% *}
      if [[ ${says[${key,,}]:-} != "${want#* }" && " ${lines[*]} " != *" $want "* ]]; then
        lines+=("$want")
      fi
    done
    for want in "${sshd_base[@]}"; do
      if [[ ${says[${want%% *}]:-} != "${want#* }" ]]; then
        reasons+=("sshd has '${want%% *} ${says[${want%% *}]:-?}' for $user, not '$want'")
      fi
    done
  done
}
# ¿El sshd que corre ha leído los archivos tal como están? systemd apunta cuándo cambió de estado
# por última vez, y un reload cuenta, también el que falla: por eso se mira además cómo acabó. De los
# archivos, el ctime: un `cp -p` conserva la otra fecha. 0 sí, 1 no, 2 no se sabe.
sshd_loaded() {
  local since newest result
  result=$(systemctl show -p ReloadResult --value ssh.service 2> /dev/null)
  if [[ -z $result ]]; then return 2; fi
  if [[ $result != success ]]; then return 1; fi
  since=$(systemctl show -p StateChangeTimestamp --value ssh.service 2> /dev/null)
  if [[ -z $since ]] || ! since=$(date -d "$since" +%s 2> /dev/null); then return 2; fi
  newest=$(stat -c %Z "$sshd_main" "${sshd_conf%/*}"/*.conf 2> /dev/null | sort -n | tail -n 1)
  if [[ ! $newest =~ ^[0-9]+$ ]]; then return 2; fi
  ((newest <= since))
}

# Lo que puede hacer que sshd no se porte como dice `sshd -T -C user=…`, en `unseen`: un Match por
# dirección, un archivo de otro sitio o unas opciones en su orden de arranque. 1 si no se sabe.
unseen=
sshd_unseen() {
  local other options
  unseen=
  # awk y no cat: a un archivo sin su último salto de línea se le pegaría el siguiente.
  other=$(awk 1 "$sshd_main" "${sshd_conf%/*}"/*.conf) || return 1
  if grep -qiE '^[[:space:]]*match([[:space:]=]|$)' <<< "$other"; then
    unseen="there is a Match in its files, and sshd -T does not show what it does"
  elif grep -iE '^[[:space:]]*include([[:space:]=]|$)' <<< "$other" \
    | grep -qvE "^[[:space:]]*Include[[:space:]]+${sshd_conf%/*}/\*\.conf[[:space:]]*\$"; then
    unseen="its files include others that this script does not look at"
  fi
  if [[ ! -e /etc/default/ssh ]]; then return 0; fi
  options=$(cat /etc/default/ssh) || return 1
  options=$(sed -n 's/^[[:space:]]*SSHD_OPTS=//p' <<< "$options" | tr -d "\"' ")
  if [[ -n $options ]]; then
    unseen="it starts with options of its own (SSHD_OPTS in /etc/default/ssh)"
  fi
}
# Que ssh.service acabe en `active` tras un reload. Mientras sshd vuelve a leer sus archivos, systemd
# puede decir `reloading`: no es un fallo, se espera un poco.
sshd_active() {
  local said
  for _ in {1..20}; do
    said=$(systemctl is-active ssh.service 2> /dev/null)
    if [[ $said == active ]]; then return 0; fi
    if [[ $said != reloading ]]; then return 1; fi
    sleep 0.5
  done
  return 1
}

# Las llaves de un usuario se leen con su usuario, no como root: la carpeta es suya y puede poner ahí
# un enlace o una tubería. Sin el candado (el 9): es lo único que corre con otro usuario, y ese otro
# podría quedárselo. Y lo que sale lo lee root con su propio tope: un proceso suyo podría no soltar
# nunca la salida.
key_file() { # usuario, archivo: su contenido
  if [[ $1 == root ]]; then
    timeout -k 2 10 head -c 1000000 -- "$2"
  else
    timeout -k 2 10 runuser -u "$1" -- head -c 1000000 -- "$2"
  fi 2> /dev/null 9>&- | timeout 12 head -c 1000000
}
key_names() { # llaves por la entrada: su huella y su nombre
  local line
  while read -r line; do
    ssh-keygen -lf - <<< "$line" 2> /dev/null | cut -d ' ' -f 2- \
      || echo "(a line that ssh-keygen cannot read)"
  done
}
only_keys() { sed -e 's/^[[:space:]]*//' -e '/^#/d' -e '/^$/d'; } # sin comentarios ni vacías
home_of() { getent passwd "$1" | cut -d : -f 6; }
keys_sum() { # el sha256 de los authorized_keys de quienes entran
  local user text
  for user in "${logins[@]}"; do
    text=$(key_file "$user" "$(home_of "$user")/.ssh/authorized_keys" && echo x) || return 1
    printf '%s %s\n' "$user" "$(sha256sum <<< "$text" | cut -d ' ' -f 1)"
  done
}
# Añade a `reasons` toda llave que dejaría de entrar con lo de sshd_wanted: las que se saltan el
# toque y las de un authorized_keys2. Mira a todos los usuarios, no solo a los que esperamos.
keys_excluded() {
  local user home file text bad name line _
  while IFS=: read -r user _ _ _ _ home _; do
    for file in "$home/.ssh/authorized_keys" "$home/.ssh/authorized_keys2"; do
      if [[ ! -e $file && ! -L $file ]]; then continue; fi
      if ! text=$(key_file "$user" "$file"); then
        reasons+=("cannot read $file")
        continue
      fi
      bad=$(only_keys <<< "$text")
      if [[ $file == *keys2 ]]; then
        name="is in $file, which sshd would stop reading"
      else
        bad=$(grep -i 'no-touch-required' <<< "$bad")
        name="in $file says no-touch-required"
      fi
      if [[ -z $bad ]]; then continue; fi
      while read -r line; do reasons+=("this key $name: $line"); done < <(key_names <<< "$bad")
    done
  done < <(getent passwd)
  for user in "${logins[@]}"; do
    home=$(home_of "$user")
    if [[ -z $home ]]; then
      reasons+=("there is no user $user")
    elif ! key_file "$user" "$home/.ssh/authorized_keys" | only_keys | ssh-keygen -lf - \
      > /dev/null 2>&1; then
      reasons+=("no key that ssh-keygen can read in $home/.ssh/authorized_keys")
    fi
  done
}
# Todo lo que impide tocar sshd, en `reasons` (sshd_missing ya ha puesto lo suyo).
sshd_blockers() {
  local user line why rc=0
  if [[ ! -f $sshd_conf || -L $sshd_conf ]]; then
    reasons+=("$sshd_conf is not there: write it first, with root by key only")
    return
  fi
  for line in "${lines[@]}"; do
    if grep -qiE "^[[:space:]]*${line%% *}([[:space:]=]|\$)" "$sshd_conf"; then
      reasons+=("$sshd_conf already has a ${line%% *}, with something else")
    fi
  done
  "$sshd" -t > /dev/null 2>&1 || reasons+=("sshd -t does not accept the files as they are now")
  sshd_active || reasons+=("ssh.service is not active")
  if ! sshd_unseen; then
    reasons+=("cannot read all the files of sshd")
  elif [[ -n $unseen ]]; then
    reasons+=("$unseen")
  fi
  sshd_loaded || rc=$?
  if ((rc == 1)); then
    why="its files changed after sshd last read them, or its last reload failed. If they are right,"
    why+=" with another session open, systemctl reload ssh, and run this again"
    reasons+=("$why")
  elif ((rc == 2)); then
    reasons+=("systemd does not say when sshd last read its files")
  fi
  # De dónde salen las llaves hoy: si es de otro sitio, el AuthorizedKeysFile de aquí las quitaría.
  for user in "${logins[@]}"; do
    sshd_says "$user" || continue
    if [[ ! ${says[authorizedkeysfile]:-} =~ ^\.ssh/authorized_keys( \.ssh/authorized_keys2)?$ ]]; then
      reasons+=("the keys of $user are read from '${says[authorizedkeysfile]:-?}'")
    fi
    if [[ ! ${says[authenticationmethods]:-} =~ ^(any|publickey)$ ]]; then
      reasons+=("$user enters with '${says[authenticationmethods]:-?}'")
    fi
    if [[ ${says[authorizedkeyscommand]:-none} != none || ${says[trustedusercakeys]:-none} != none ]]; then
      reasons+=("some keys of $user do not come from a file (AuthorizedKeysCommand, TrustedUserCAKeys)")
    fi
  done
  keys_excluded
}
undo_time() { date -u -d "@$(< "$undo/due")" '+%H:%M UTC' 2> /dev/null || echo "5 minutes from then"; }
look_sshd() {
  local rc=0 due
  if [[ -d $undo ]]; then
    st[sshd]='wait'
    pending=1
    # Un temporizador que ya saltó también sale `active`: solo cuenta si su hora no ha pasado.
    due=$(cat "$undo/due" 2> /dev/null)
    if undo_retrying; then
      echo "WAITING: a change of sshd that is being undone: cayi-sshd-undo.service is running, or tries" \
        "again every 30 s. Keep a session open"
    elif [[ $(systemctl is-active cayi-sshd-undo.timer 2> /dev/null) == active \
      && $due =~ ^[0-9]+$ ]] && ((due > $(date +%s))); then
      echo "WAITING: a change of sshd that no new connection has confirmed. Without that, it goes" \
        "back by itself at $(undo_time)"
    else
      echo "NOT CHECKED: a change of sshd is not confirmed, and it cannot tell that anything will undo" \
        "it by itself. Keep a session open, and run this again"
    fi
    return
  fi
  if ! sshd_missing; then
    unknown sshd "sshd: 'sshd -T' does not say what applies to ${logins[*]}"
    return
  fi
  if ((${#lines[@]} == 0 && ${#reasons[@]} == 0)); then
    if ! sshd_unseen; then
      unknown sshd "sshd: cannot read all its files"
      return
    elif [[ -n $unseen ]]; then
      unknown sshd "sshd: $unseen"
      return
    fi
    sshd_loaded || rc=$?
    case $rc in
      0) ok sshd "sshd: for ${logins[*]}, only keys, a touch with every FIDO key, only" \
        ".ssh/authorized_keys and no X11 (what sshd -T says; it has reloaded since they changed)" ;;
      1) hand sshd "sshd: its files are right, but they changed after sshd last read them, or its last" \
        "reload failed. With another session open: systemctl reload ssh" ;;
      *) unknown sshd "sshd: its files are right, but systemd does not say when sshd read them" ;;
    esac
    return
  fi
  if [[ -f $store/sshd-undone/undone-at ]]; then
    echo "note: a change of sshd was undone on $(date -u -d "@$(< "$store/sshd-undone/undone-at")" \
      '+%F at %H:%M UTC'): nobody confirmed it, or it did not work"
  fi
  sshd_blockers
  if ((${#reasons[@]})); then
    hand sshd "sshd: it is not touched, because:"
    printf '  - %s\n' "${reasons[@]}"
  else
    todo sshd "sshd: add to $sshd_conf: $(printf '%s; ' "${lines[@]}")then confirm it from a new" \
      "connection"
  fi
}

# Programa la vuelta atrás, y comprueba que systemd la tiene. Con sync: si se va la luz justo después,
# la copia y las unidades tienen que estar en el disco.
arm() {
  put_file "$units/cayi-sshd-undo.service" < "$here/cayi-sshd-undo.service" \
    && put_file "$units/cayi-sshd-undo.timer" < "$here/cayi-sshd-undo.timer" \
    && sync -f "$undo" && sync -f "$units" \
    && systemctl daemon-reload \
    && systemctl enable cayi-sshd-undo.timer 2> /dev/null \
    && systemctl restart cayi-sshd-undo.timer \
    && [[ $(systemctl is-active cayi-sshd-undo.timer 2> /dev/null) == active ]] \
    && [[ $(systemctl is-enabled cayi-sshd-undo.timer 2> /dev/null) == enabled ]] \
    && date -d "+$undo_after seconds" +%s > "$undo/due" # lo último: solo dice lo que ya está puesto
}
# ¿Sigue puesta la vuelta atrás, y sin haber empezado?
undo_ready() {
  [[ -f $undo/saved.conf ]] \
    && [[ $(systemctl is-active cayi-sshd-undo.timer 2> /dev/null) == active ]] \
    && [[ $(systemctl is-active cayi-sshd-undo.service 2> /dev/null) == inactive ]]
}
# Una vuelta atrás que falló se repite sola a los 30 s: que ninguna de antes corra en mitad de esto.
stop_undo() {
  systemctl stop cayi-sshd-undo.service 2> /dev/null
  systemctl reset-failed cayi-sshd-undo.service 2> /dev/null
  [[ $(systemctl is-active cayi-sshd-undo.service 2> /dev/null) == inactive ]]
}
undo_retrying() { # ¿corre, o espera para repetirse?
  [[ $(systemctl is-active cayi-sshd-undo.service 2> /dev/null) == activating ]]
}
undo_now() { # por qué
  local next=${sshd_conf%/*}/.00-hardening.conf.new
  failed "sshd: $1. Going back to how it was"
  stop_undo
  if [[ -f $undo/undo.sh ]]; then
    rm -f "$undo/reloaded" # este cambio ya no lo confirma nadie
    if bash "$undo/undo.sh"; then return; fi
    if arm; then
      failed "sshd: it could not go back now: it tries again by itself at $(undo_time)"
      return
    fi
    # Ni una cosa ni otra (¿/etc de solo lectura?). Su servicio se repite cada 30 s sin escribir nada
    # antes; el intento de aquí ya ha acabado, así que no corren dos a la vez.
    systemctl start --no-block cayi-sshd-undo.service 2> /dev/null
    sleep 1
    if undo_retrying; then
      failed "sshd: it could not go back now: cayi-sshd-undo.service tries again every 30 s. Do NOT" \
        "close the sessions you have open"
      return
    fi
  # Ya corrió, y el archivo nuevo llegó después: se quita con la copia que ella guardó.
  elif cp -p "$store/sshd-undone/saved.conf" "$next" && mv -T "$next" "$sshd_conf" \
    && systemctl reload ssh.service; then
    echo "-- sshd is back to how it was"
    return
  fi
  failed "sshd: it could not go back. Do NOT close the sessions you have open: look at $sshd_conf," \
    "and at the copy of before, saved.conf, in $undo or $store/sshd-undone"
}

# Cuándo ha pasado algo, en centésimas desde el arranque: no depende del reloj, y es como cuenta el
# núcleo cuándo empezó cada proceso (USER_HZ, 100 en Linux). Con el arranque delante; 1 si falta algo.
since_boot() { # centésimas
  local boot
  boot=$(< /proc/sys/kernel/random/boot_id) || return 1
  [[ $boot =~ ^[0-9a-z-]+$ && $1 =~ ^[0-9]+$ ]] && echo "$boot $1"
}
boot_now() {
  local up
  read -r up _ < /proc/uptime && since_boot "${up/./}"
}
# Cuándo entró la conexión de la que cuelga este script: cuándo empezó su sshd-session. 1 si no
# cuelga de ninguna. SSH_CONNECTION no lo dice, ni distingue otra sesión abierta desde antes.
entered() {
  local pid=$PPID name line fields found=''
  while ((pid > 1)); do
    { name=$(< "/proc/$pid/comm") && line=$(< "/proc/$pid/stat"); } 2> /dev/null || return 1
    read -r -a fields <<< "${line##*) }" # tras el nombre, que puede llevar de todo
    if [[ $name == sshd-session ]]; then found=${fields[19]:-}; fi
    pid=${fields[1]:-}
    [[ $pid =~ ^[0-9]+$ ]] || return 1
  done
  since_boot "$found"
}
do_sshd() {
  local line more='' next=${sshd_conf%/*}/.00-hardening.conf.new staged=$store/.sshd-undo-new
  if [[ -z ${SSH_CONNECTION:-} ]]; then
    failed "sshd: only from an ssh connection (scripts/deploy-host.sh): another one confirms it"
    return 1
  fi
  # Sin nadie al otro lado no hay quien confirme.
  echo "-- sshd: the undo first, then the change" || return 1
  # Otra vez, por lo que haya cambiado mientras trabajaba apt.
  if ! sshd_missing || { sshd_blockers; ((${#reasons[@]})); }; then
    failed "sshd: something changed since step 1. Not touched: ${reasons[*]:-sshd -T fails}"
    return 1
  fi
  rm -rf "$staged"
  if ! { install -d -m 0700 "$staged" && cp -p "$sshd_conf" "$staged/saved.conf" \
    && install -m 0700 "$here/sshd-undo.sh" "$staged/undo.sh" \
    && keys_sum > "$staged/keys" && cp -p "$sshd_conf" "$sshd_before" \
    && cp -p "$sshd_conf" "$next"; }; then
    rm -rf "$staged" "$next" "$sshd_before"
    failed "sshd: cannot save how it is now. Not touched"
    return 1
  fi
  # Lo de antes, tal cual, y detrás solo lo que falta.
  if [[ -n $(tail -c 1 "$sshd_conf") ]]; then more=$'\n'; fi
  for line in "${lines[@]}"; do more+=$line$'\n'; done
  if ! printf '%s' "$more" >> "$next" || ! sha256sum < "$next" > "$staged/new.sha256" \
    || ! stop_undo || ! mv -T "$staged" "$undo"; then
    rm -rf "$staged" "$next" "$sshd_before"
    failed "sshd: cannot write the new file, or an earlier undo is still running. Not touched"
    return 1
  fi
  if ! arm; then
    rm -f "$next"
    undo_now "cannot schedule the undo, so the change is not made"
    return 1
  fi
  echo "-- if no new connection confirms it, sshd goes back by itself at $(undo_time)"
  # Desde aquí, todo fallo o corte acaba en la vuelta atrás.
  if ! mv -T "$next" "$sshd_conf"; then
    undo_now "cannot put the new file"
    return 1
  fi
  if ! "$sshd" -t; then
    undo_now "sshd -t does not accept the new file"
    return 1
  fi
  if ! sshd_missing || ((${#lines[@]} || ${#reasons[@]})); then
    undo_now "with the new file, sshd -T still does not say what it should"
    return 1
  fi
  # Justo antes y justo después: que la vuelta atrás no haya corrido entre medias.
  if ! undo_ready; then
    undo_now "the undo is not waiting any more"
    return 1
  fi
  if ! systemctl reload ssh.service || ! sshd_active; then
    undo_now "sshd does not reload"
    return 1
  fi
  if ! boot_now 2> /dev/null > "$undo/reloaded" || ! undo_ready; then
    undo_now "the undo is not waiting any more, or when sshd reloaded cannot be written"
    return 1
  fi
  echo "-- sshd reloaded with the new file"
}

# La llave que ha abierto esta conexión, si lo dice el journal de sshd. Solo se puede fiar de su
# unidad: en el resto escribe cualquiera.
this_key() {
  local from port _
  read -r from port _ <<< "${SSH_CONNECTION:-}"
  [[ -n $port ]] || return 1
  journalctl -u ssh.service --since -15min --no-pager -o cat 2> /dev/null \
    | awk -v said="Accepted publickey for root from $from port $port " \
      'index($0, said) == 1' | tail -n 1 \
    | grep -oE 'SHA256:[A-Za-z0-9+/]+'
}

# La única forma de que el cambio se quede: lo llama una conexión que ha entrado con el sshd nuevo.
confirm_sshd() {
  local timer service user text key reloaded mine
  if [[ ! -s $undo/reloaded ]]; then
    failed "sshd: the change was cut before sshd read it: this connection proves nothing"
    return 1
  fi
  read -r -a reloaded < "$undo/reloaded"
  if ((${#reloaded[@]} != 2)) || ! mine=$(entered); then
    failed "sshd: cannot tell when this connection got in, so it proves nothing"
    return 1
  fi
  # En otro arranque, el sshd de ahora ya empezó con el archivo nuevo.
  if [[ ${mine% *} == "${reloaded[0]}" ]] && ((${mine#* } <= reloaded[1])); then
    failed "sshd: this connection got in before sshd read the change: it proves nothing"
    return 1
  fi
  if ! sshd_missing || ((${#lines[@]} || ${#reasons[@]})); then
    failed "sshd: sshd -T does not say what it should: ${lines[*]} ${reasons[*]}"
    return 1
  fi
  systemctl disable --now cayi-sshd-undo.timer 2> /dev/null
  timer=$(systemctl is-active cayi-sshd-undo.timer 2> /dev/null)
  service=$(systemctl is-active cayi-sshd-undo.service 2> /dev/null)
  # Con el temporizador ya parado: si la vuelta atrás no corre y el archivo es el nuevo, no va a
  # correr.
  if [[ $timer != inactive || $service != inactive ]] \
    || ! sha256sum < "$sshd_conf" | cmp -s - "$undo/new.sha256"; then
    failed "sshd: the undo is running, or cannot be cancelled (timer '$timer', service" \
      "'$service'), or $sshd_conf is not the one this script wrote"
    if [[ -d $undo && $service != activating ]]; then arm || true; fi
    return 1
  fi
  if ! text=$(keys_sum); then
    echo "NOT CHECKED: cannot read the authorized_keys of ${logins[*]}, so it cannot tell whether they" \
      "are the same as before"
    keys_changed=1
  elif [[ $text != "$(< "$undo/keys")" ]]; then
    echo "WARNING: an authorized_keys of ${logins[*]} is not the one from before the change. This" \
      "script does not touch them: see who did"
    keys_changed=1
  else
    echo "ok: the authorized_keys of ${logins[*]} are the same as before (sha256)"
  fi
  rm -rf "$store/sshd-before" "$store/sshd-undone"
  if ! mv -T "$undo" "$store/sshd-before"; then
    failed "sshd: the undo is cancelled, but $undo cannot be moved"
    return 1
  fi
  rm -f "$units/cayi-sshd-undo.timer" "$units/cayi-sshd-undo.service" "$sshd_before"
  systemctl daemon-reload
  echo "ok: sshd: this new connection got in, so the change stays (the file from before, in" \
    "$store/sshd-before/saved.conf)"
  # Qué llave ha entrado, si el journal lo dice: es la única probada.
  key=$(this_key)
  for user in "${logins[@]}"; do
    if ! text=$(key_file "$user" "$(home_of "$user")/.ssh/authorized_keys" | only_keys | key_names) \
      || [[ -z $text ]]; then
      echo "  $user: NOT CHECKED: cannot read its keys"
      continue
    fi
    while read -r line; do
      if [[ $user == root && -n $key && $line == "$key "* ]]; then
        echo "  $user: proved, it opened this connection: $line"
      else
        echo "  $user: not tried, but nothing excludes it: $line"
      fi
    done <<< "$text"
  done
}

# --- Las tres órdenes -----------------------------------------------------------------------------

look() {
  pending=$keys_changed
  st=()
  look_packages
  look_zram
  look_journal
  look_reboot
  look_mail
  look_sshd
}
finish() {
  local key name
  if [[ $order == apply && ${st[sshd]} == wait && -s $undo/reloaded ]]; then exit 10; fi
  if ((pending)); then
    echo "== Not finished: see the lines above that are not ok"
    exit 1
  fi
  key=$(this_key)
  if [[ -n $key ]]; then
    name=$(key_file root "$(home_of root)/.ssh/authorized_keys" | only_keys | key_names \
      | grep -F "$key " | head -n 1)
    echo "== Ready: all of it is as it should, and this connection got in with ${name:-$key}"
  else
    echo "== All of it is as it should, but the journal does not say which key opened this connection"
  fi
  exit 0
}

order=${1:-}
reboot_at=
case "$order $#" in
  "check 1" | "apply 1" | "confirm 1") ;;
  "apply 3")
    [[ $2 == --reboot-at && $3 =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] \
      || refuse "--reboot-at wants an hour, HH:MM, in Madrid"
    reboot_at=$3
    ;;
  *) refuse "usage: setup.sh check | apply [--reboot-at HH:MM] | confirm" ;;
esac
[[ $EUID -eq 0 ]] || refuse "run it as root"
foreign=$(find "$here" ! -user root -print -quit) || refuse "cannot tell who owns $here"
[[ -z $foreign ]] || refuse "$foreign is not root's: whoever owns it could change what root runs"
for f in "${files[@]}"; do
  [[ -f $here/$f && ! -L $here/$f ]] || refuse "$here/$f is missing or not a regular file"
done
if ! grep -qx 'ID=debian' /etc/os-release || ! grep -qx 'VERSION_ID="13"' /etc/os-release; then
  refuse "this is not Debian 13"
fi
[[ -d /run/systemd/system ]] || refuse "systemd does not run this server"
for tool in apt-get apt-cache apt-config apt-mark dpkg-query ss ssh-keygen systemctl \
  systemd-analyze journalctl runuser getent timeout flock sha256sum awk; do
  command -v "$tool" > /dev/null || refuse "$tool is missing"
done
[[ -x $sshd ]] || refuse "$sshd is missing"

if [[ $order == check ]]; then
  echo "== What there is (nothing changes)"
  look
  finish
fi

install -d -m 0700 "$store" || refuse "cannot make $store"
exec 9>> "$store/lock"
flock -n 9 || refuse "another setup.sh is still working on this server: wait for it to finish"

if [[ $order == confirm ]]; then
  if [[ -d $undo ]] && ! confirm_sshd; then exit 11; fi
  echo "== What there is now, measured again"
  look
  finish
fi

echo "== 1. What there is and what is going to change (nothing changes yet)"
# Lo que dejó una pasada cortada. Esta conexión es nueva: si sshd ya había leído el cambio, es la
# prueba que faltaba; si no, vuelve a como estaba y se empieza otra vez.
rm -rf "$store/.sshd-undo-new" "${sshd_conf%/*}/.00-hardening.conf.new"
if [[ -d $undo ]] && ! confirm_sshd && [[ -d $undo ]]; then
  undo_now "an earlier run was cut in the middle"
fi
if [[ ! -d $undo ]]; then rm -f "$sshd_before"; fi
look
if [[ " ${st[*]} " != *" todo "* ]]; then
  echo "== 2. Nothing to change"
  finish
fi
echo "== 2. Changes"
if [[ ${st[packages]} == todo ]]; then do_packages; fi
if [[ ${st[zram]} == todo ]]; then do_zram; fi
if [[ ${st[journal]} == todo ]]; then do_journal; fi
if [[ ${st[reboot]} == todo ]]; then do_reboot; fi
if [[ ${st[mail]} == todo ]]; then do_mail; fi
if [[ ${st[sshd]} == todo ]]; then do_sshd; fi
echo "== 3. What there is now, measured again"
look
finish
