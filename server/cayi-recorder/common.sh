# shellcheck shell=bash
# shellcheck disable=SC2034 # lo que se pone aquí lo usan install.sh, admin.sh, uninstall.sh y jails.sh
# Lo que comparten install.sh, admin.sh y uninstall.sh: nombres, rutas, reiniciar el mark midiendo el
# corte y la comprobación de las jaulas. Se carga con `source`.
#
# Las jaulas se prueban con lo de las alarmas (server/cayi-alarms/: checks.sh, jails.sh y
# jail-probe.sh), sin cambiarlo: viaja en el mismo tar y se copia con cada versión, así que esto no
# necesita que las alarmas estén instaladas, ni le afecta que se quiten.

base=/opt/cayi-recorder
units=/etc/systemd/system
state=/var/lib/hl-recorder
etc=/etc/cayi-recorder
candles_user=hl-candles
mark_user=hl-mark
candles_unit=cayi-candles.service
timer_unit=cayi-candles.timer
mark_unit=cayi-mark.service
units_installed=("$candles_unit" "$timer_unit" "$mark_unit")
candles_dirs=(candles funding meta fees tmp)
mark_dirs=(marks marks-tmp)
intervals=(1m 5m 15m 30m 1h 4h 1d)

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
shared=$here # instalado, todo junto; en el tar, en la carpeta de las alarmas
if [[ ! -f $shared/jails.sh ]]; then shared=$here/../cayi-alarms; fi
# shellcheck source=server/cayi-alarms/checks.sh
source "$shared/checks.sh"
# shellcheck source=server/cayi-alarms/jails.sh
source "$shared/jails.sh"
# jails.sh está escrito para las alarmas: sus funciones leen esto al usarlas.
probe_base=$base
probe_state=$state
jails_record=$base/jails-checked
secrets=("$etc/candles-healthcheck-url" "$etc/extras-healthcheck-url" "$etc/mark-healthcheck-url")

# Dice si están los grabadores de Python: entonces es SOUTH, y /var/lib/hl-recorder es suya.
python_recorders() {
  [[ -e /opt/hl-recorder || -e $units/hl-recorder.service || -e $units/hl-mark-recorder.service ]]
}
# Uno a la vez entre install, uninstall y healthcheck; se suelta al salir. Solo lo abre root: `flock`
# funciona con un archivo abierto para leer, y cualquiera podría cogerlo y no dejar instalar.
take_lock() {
  local mask
  mask=$(umask)
  umask 077
  exec 8> /run/cayi-recorder.lock
  umask "$mask"
  flock -n 8
}

# --- El mark ---------------------------------------------------------------------------------
# Root no abre nada dentro de las carpetas de los grabadores: lo hace como su dueño (as_user), y lo
# leído se comprueba antes de usarlo.

mark_pid() { systemctl show -p MainPID --value "$mark_unit" 2> /dev/null || true; }
# La hora de llegada (ms) de una línea de precios; nada si no lo es.
price_time() { sed -nE 's/^\{"t":([0-9]{13}),"mark":".*$/\1/p' <<< "$1"; }
# El primer precio que escribió el proceso `pid`: su archivo lleva el pid en el nombre.
first_price() { # pid
  # shellcheck disable=SC2016 # lo expande el bash de dentro
  price_time "$(as_user "$mark_user" timeout 5 bash -c \
    'grep -hm 1 "\"mark\":" -- "$1"/marks-tmp/*."$2".jsonl | head -n 1 | head -c 2000' \
    _ "$state" "$1" 2> /dev/null | tr -d '\0')"
}
# El último precio sellado.
last_sealed_price() {
  # shellcheck disable=SC2016
  price_time "$(as_user "$mark_user" timeout 20 bash -c '
    newest=$(find "$1/marks" -maxdepth 1 -name "*.jsonl.gz" | sort | tail -n 1)
    [[ -n $newest ]] && gzip -dc -- "$newest" | grep "\"mark\":" | tail -n 1 | head -c 2000' \
    _ "$state" 2> /dev/null | tr -d '\0')"
}
# Reinicia el grabador del mark con lo que haya instalado (el de antes sella al parar) y espera a que el
# proceso nuevo escriba un precio. Sale con 1, tras decirlo, si no lo hace. Dice cuánto mark ha costado,
# medido en lo grabado: del último precio sellado por el de antes al primero del nuevo.
restart_mark() { # segundos que se le dan para el primer precio
  local wait=$1 old pid='' last first='' i
  old=$(mark_pid)
  mark_since=$(date +%s)
  # Sin esperar: con Type=notify, un binario que no llega a estar listo tendría esto 90 s parado.
  systemctl restart --no-block "$mark_unit"
  for ((i = 0; i < 75; i++)); do # el de antes tiene 60 s para sellar y salir (TimeoutStopSec=)
    pid=$(mark_pid)
    if [[ $pid =~ ^[1-9][0-9]*$ && $pid != "$old" ]]; then break; fi
    pid=''
    sleep 1
  done
  if [[ -z $pid ]]; then
    echo "the mark recorder did not start again in $i s" >&2
    return 1
  fi
  for ((i = 0; i <= wait; i++)); do
    first=$(first_price "$pid")
    if [[ -n $first ]]; then break; fi
    sleep 1
  done
  if [[ -z $first ]]; then
    echo "the mark recorder (pid $pid) wrote no price in $wait s; its journal:" >&2
    journalctl -u "$mark_unit" --since "@$mark_since" -n 20 --no-pager -o cat >&2 || true
    return 1
  fi
  last=$(last_sealed_price)
  if [[ $old =~ ^[1-9][0-9]*$ && -n $last ]] && ((first >= last)); then
    printf 'ok: the mark recorder writes prices; the change cost %d.%d s of mark (from %s to %s UTC)\n' \
      $(((first - last) / 1000)) $((((first - last) % 1000) / 100)) \
      "$(date -u -d "@$((last / 1000))" +%T)" "$(date -u -d "@$((first / 1000))" +%T)"
  else
    echo "ok: the mark recorder writes prices, since $(date -u -d "@$((first / 1000))" '+%F %T') UTC"
  fi
}

# --- Las velas -------------------------------------------------------------------------------

# Espera a que acabe la pasada que haya en marcha (un oneshot que corre está `activating`).
wait_pass() {
  local i
  for ((i = 0; i < 180; i++)); do # el doble de lo normal: su TimeoutStartSec= son 870 s
    [[ $(systemctl show -p ActiveState --value "$candles_unit") == *activating* ]] || return 0
    if ((i == 0)); then echo "a pass of the candles is running: waiting for it"; fi
    sleep 5
  done
  echo "a pass of the candles is still running after 15 min" >&2
  return 1
}
# El `<fin>` del último archivo de una carpeta de las velas (AAAAMMDDTHHMMSSZ); nada si no hay.
newest_end() { # carpeta
  as_user "$candles_user" timeout 20 find "$state/$1" -maxdepth 1 -name '*.json.gz' -printf '%f\n' \
    2> /dev/null | sed -nE 's/^([0-9]{8}T[0-9]{6}Z)\.json\.gz$/\1/p' | sort | tail -n 1
}
# Lanza una pasada y dice cómo fue. Vale (0) si selló los 7 intervalos, aunque saliera con 1: entonces
# avisa y dice qué falló. Con 1 si no.
test_pass() {
  local before code=0 said interval end missing=() why
  before=$(date -u +%Y%m%dT%H%M%SZ)
  pass_since=$(date +%s)
  if [[ -z $(newest_end candles/1m) ]]; then
    echo "the first pass asks for all the history: about 6 minutes without a word. Leave it alone"
  fi
  systemctl reset-failed "$candles_unit" > /dev/null 2>&1 || true
  systemctl start "$candles_unit" \
    || code=$(systemctl show -p ExecMainStatus --value "$candles_unit" || echo '?')
  journalctl --sync > /dev/null 2>&1 || true
  said=$(journalctl -u "$candles_unit" --since "@$pass_since" --no-pager -o cat || true)
  printf '%s\n' "$said"
  for interval in "${intervals[@]}"; do
    end=$(newest_end "candles/$interval")
    if [[ -z $end || $end < $before ]]; then missing+=("$interval"); fi
  done
  why=$(grep -vE '(, [0-9]+ bytes$|^done in |^healthcheck( of [a-z, ]+)?: |^(Starting|Finished|Started|Stopped) |^cayi-candles\.service: )' \
    <<< "$said" || true)
  if ((${#missing[@]})) || [[ ! $code =~ ^[01]$ ]]; then
    echo "the pass failed (exit $code) and did not record: ${missing[*]:-(all the candles are there)}" >&2
    if [[ -n $why ]]; then printf 'what it said:\n%s\n' "$why" >&2; fi
    jail_hint "$code" "$said" >&2
    return 1
  fi
  if ((code)); then
    echo "WARNING: all the candles were recorded, but the pass ended with 1. What failed:" >&2
    printf '%s\n' "${why:-(it did not say; the whole output is above)}" >&2
    echo "What to do about each one: server/cayi-recorder/README.md, \"Si llega un /fail\"" >&2
    return 0
  fi
  echo "ok: a pass recorded the ${#intervals[@]} intervals"
}

# --- Las jaulas ------------------------------------------------------------------------------

# Lo que las de las alarmas no miran: que enlaza de su carpeta temporal a la de lo sellado (con dos
# montajes, link() daría EXDEV y no sellaría nada) y que LoadCredential= le da sus URL. Vacía y sin ella
# el binario dice lo mismo, "no URL": por eso se mira aquí.
check_seals() { # unidad, de, a, credencial...
  local unit=$1 link="link:$state/$2:$state/$3" what found key
  shift 3
  # %d: la carpeta de credenciales de la unidad (systemd.unit(5)).
  probe "$unit" jail "" "$link" "${@/#/read:%d/}"
  case ${got["$unit jail $link"]:-nothing} in
    linked) echo "ok: $unit seals: it links from its temporary folder" ;;
    exdev) bad "$unit cannot link from its temporary folder (two mounts): it would seal nothing" ;;
    *) unknown "$unit: the link that seals says '${got["$unit jail $link"]:-nothing}'" ;;
  esac
  for what; do
    found=nothing
    for key in "${!got[@]}"; do
      if [[ $key == "$unit jail read:"*/run/credentials/*"/$what" ]]; then found=${got[$key]}; fi
    done
    if [[ $found == read ]]; then
      echo "ok: LoadCredential= works: $unit sees its $what"
    else
      bad "$unit does not see its credential $what (the probe says '$found')"
    fi
  done
}
# ops entra sin root a llevarse lo grabado (scripts/hl-send.sh): con una sola carpeta cerrada no manda
# nada. Y no lee las URL.
check_reader() {
  local dir path
  if ! id -u ops > /dev/null 2>&1; then
    pending+=(user:ops)
    return
  fi
  for dir in "${candles_dirs[@]}" "${mark_dirs[@]}"; do
    can_read ops "$state/$dir" || { unknown "ops cannot read $state/$dir, which it needs"; return; }
  done
  for path in "${secrets[@]}"; do
    if can_read ops "$path"; then bad "ops READS $path"; fi
  done
  echo "ok: ops reads all of $state, and none of the URLs in $etc"
}
# La de las alarmas, con lo de aquí. Sale con lo mismo que ella: 0 bien, 1 algo nuestro, 2 si no contesta
# Hyperliquid o el DNS, 3 si solo falta Healthchecks.
check_jails() {
  local reached="api.hyperliquid.xyz hc-ping.com" roots="$state /etc /opt/cayi-recorder /var/lib"
  local private="${secrets[*]} /root" closed='' path
  # Lo de las alarmas, si están.
  for path in /etc/cayi-alarms /etc/cayi-notify /var/lib/cayi-alarms; do
    if [[ -e $path ]]; then private+=" $path"; fi
  done
  if [[ -e /run/dbus ]]; then closed=/run/dbus; fi
  got=() ours=0 outside=() pending=()
  open_dir=$(mktemp -d /run/cayi-jail.XXXXXX)
  chmod 1777 "$open_dir"
  check_online "$candles_unit" "$candles_user" "$state/candles" "$state/candles" "$reached" "$private" \
    "$state/marks $state/marks-tmp $roots" "$closed"
  check_online "$mark_unit" "$mark_user" "$state/marks" "$state/marks" "$reached" "$private" \
    "$state/candles $state/funding $state/meta $state/fees $state/tmp $roots" "$closed"
  check_seals "$candles_unit" tmp candles healthcheck-url healthcheck-url-extras
  check_seals "$mark_unit" marks-tmp marks healthcheck-url
  check_reader
  rm -rf -- "$open_dir"
  retry_outside "$retry_wait" "$retry_times"
  write_record
  if ((${#pending[@]})); then echo "NOT CHECKED YET, it is not there: ${pending[*]}"; fi
  if ((ours)); then
    echo "jails: $ours checks fail or could not be done (above): not a matter of repeating" >&2
    return 1
  elif outside_required; then
    echo "jails: nothing of ours fails, but Hyperliquid or the DNS does not answer (above): repeat" \
      "later" >&2
    return 2
  elif ((${#outside[@]})); then
    echo "WARNING: jails: nothing of ours fails, but Healthchecks does not answer, so its way out is" \
      "NOT CHECKED (above): deploy-recorders.sh check, later" >&2
    return 3
  fi
  echo "ok: the jails, checked from inside, each refusal with its control"
}
# El apunte de la última comprobación, con el nombre de este despliegue.
recorder_jails_report() {
  local code=0 said
  said=$(jails_report) || code=$?
  printf '%s\n' "${said//deploy-alarms.sh/deploy-recorders.sh}"
  return "$code"
}
