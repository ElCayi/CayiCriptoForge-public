#!/usr/bin/env bash
# Las órdenes pequeñas de los grabadores en el servidor, con lo ya instalado: las lanza
# scripts/deploy-recorders.sh, una conexión ssh cada una (docs/servidor.md, "Los grabadores de north").
#
#   admin.sh status                            # si graban y cómo va todo, sin cambiar nada. Como ops
#   admin.sh check                             # las jaulas, probadas desde dentro. Como root
#   admin.sh healthcheck candles|extras|mark   # la URL de su check, por stdin. Como root
#
# `status` sale con 1 si algo no graba y con 3 si graba, pero falta comprobar algo de las jaulas. La URL
# nunca va en un argumento ni sale en la salida.
set -euo pipefail
umask 077
# Con la conexión cortada, escribir daría SIGPIPE, que mata bash a medias. Ignorado, la escritura falla y
# el script sale por su trampa.
trap '' PIPE

fail() {
  echo "admin: $*" >&2
  exit 1
}
[[ -e /opt/cayi-recorder/current ]] \
  || fail "the recorders are not installed (deploy-recorders.sh install)"
# shellcheck source=server/cayi-recorder/common.sh
source /opt/cayi-recorder/current/common.sh

ago() { # segundos
  if (($1 < 120)); then echo "$1 s ago"; else echo "$(($1 / 60)) min ago"; fi
}
# Lo que se graba, mirado en los archivos: que una unidad esté activa no dice que grabe.
status() {
  local now wrong=() dir end at age limit unit price newest hour name
  now=$(date +%s)
  echo "version: $(readlink "$base/current")"
  for unit in "$timer_unit" "$mark_unit"; do
    if ! systemctl is-active --quiet "$unit"; then wrong+=("$unit is not running"); fi
    printf '%s: %s, %s\n' "$unit" "$(systemctl is-active "$unit" || true)" \
      "$(systemctl is-enabled "$unit" 2> /dev/null || true)"
  done
  systemctl list-timers "$timer_unit" --no-pager | sed -n 1,2p || true
  for dir in "${intervals[@]/#/candles/}" funding meta fees; do
    # Tres pasadas de margen; el funding es de cada hora, y lo demás, de cada día.
    limit=2700
    case $dir in funding) limit=9000 ;; meta | fees) limit=90000 ;; esac
    end=$(find "$state/$dir" -maxdepth 1 -name '*.json.gz' -printf '%f\n' 2> /dev/null \
      | sed -nE 's/^([0-9]{8}T[0-9]{6}Z)\.json\.gz$/\1/p' | sort | tail -n 1 || true)
    if [[ -z $end ]]; then
      wrong+=("$dir: nothing recorded")
      continue
    fi
    at=$(date -u -d "${end:0:4}-${end:4:2}-${end:6:2} ${end:9:2}:${end:11:2}:${end:13:2}" +%s)
    age=$((now - at))
    echo "$dir: last recorded $(ago "$age")"
    if ((age > limit)); then wrong+=("$dir: nothing new in $((age / 60)) min"); fi
  done
  # El último precio, del archivo de la hora en curso.
  newest=$(find "$state/marks-tmp" -maxdepth 1 -type f -name '*.jsonl' 2> /dev/null | sort | tail -n 1 || true)
  price=$(price_time "$({ [[ -z $newest ]] || tail -n 40 -- "$newest"; } 2> /dev/null \
    | grep '"mark":' | tail -n 1 | head -c 2000 || true)")
  if [[ -z $price ]]; then
    wrong+=("the mark: no price in this hour's file")
  else
    age=$((now - price / 1000))
    if ((age < 0)); then age=0; fi
    echo "the mark: last price $(ago "$age")"
    if ((age > 60)); then wrong+=("the mark: no price in $age s"); fi
  fi
  # Lo que no se sella no llega al PC. Con 2 min de margen, lo que tarda el cambio de hora.
  hour=$(date -u -d "@$((now - 120))" +%Y%m%dT%H)
  while IFS= read -r name; do
    if [[ $name =~ ^[0-9]{8}T[0-9]{2} && ${BASH_REMATCH[0]} < $hour ]]; then
      wrong+=("the mark: the hour of $name is not sealed, so it does not reach the PC")
    fi
  done < <(find "$state/marks-tmp" -maxdepth 1 -name '*.jsonl' -printf '%f\n' 2> /dev/null | sort)
  echo "the mark, last sealed: $(find "$state/marks" -maxdepth 1 -name '*.jsonl.gz' -printf '%f\n' \
    2> /dev/null | sort | tail -n 1 || true)"
  echo "disk: $(du -sh "$state" 2> /dev/null | cut -f 1) in $state;" \
    "$(df -h --output=avail "$state" | tail -n 1 | tr -d ' ') free"
  echo "memory of the mark recorder: $(systemctl show -p MemoryCurrent -p MemoryPeak "$mark_unit" \
    | tr '\n' ' ')"
  for unit in "$candles_unit" "$mark_unit"; do
    echo "== the last lines of $unit"
    journalctl -u "$unit" -n 12 --no-pager -o short-iso || true
  done
  echo
  local jails=0
  recorder_jails_report || jails=3
  if ((${#wrong[@]})); then
    printf 'NOT RECORDING ALL: %s\n' "${wrong[@]}"
    return 1
  fi
  echo "ok: recording the candles, the funding, the rules, the fees and the mark"
  return "$jails"
}

healthcheck() { # candles, extras o mark; la URL, por stdin
  local which=$1 file url said other name=healthcheck
  case $which in
    candles | extras | mark) file=$etc/$which-healthcheck-url ;;
    *) fail "which check? candles, extras or mark" ;;
  esac
  IFS= read -r -n 300 url || [[ -n $url ]] || fail "nothing came on stdin"
  # Lo mismo que admite el binario (ping.rs).
  [[ $url =~ ^https://hc-ping\.com/[A-Za-z0-9_/-]+$ ]] \
    || fail "that is not an https://hc-ping.com/... URL; nothing changed"
  # Pegada sin verse, es fácil repetir la de otro: el "bien" de uno taparía el `/fail` del otro.
  for other in "${secrets[@]}" /etc/cayi-alarms/healthcheck-url /etc/cayi-notify/healthcheck-url; do
    if [[ $other != "$file" && -f $other && $(< "$other") == "$url" ]]; then
      fail "that URL is already in $other: each check has its own. Nothing changed"
    fi
  done
  take_lock || fail "another install, uninstall or healthcheck of the recorders is running"
  # Al salir, por donde sea, no queda a medio poner.
  trap 'rm -f -- "${etc:?}/.healthcheck-url.new"' EXIT
  printf '%s\n' "$url" > "$etc/.healthcheck-url.new"
  mv -f -- "$etc/.healthcheck-url.new" "$file"
  echo "written: the URL of the $which check"
  if [[ $which == mark ]]; then
    # La lee al arrancar.
    restart_mark 30 || fail "the URL is there, but the mark recorder does not record (above)"
    echo "its first ping comes after 5 minutes of prices: look at the $which check in" \
      "Healthchecks.io in 6 minutes: it has to be green (up)"
    return 0
  fi
  # La que esté en marcha tiene la URL de antes.
  wait_pass || fail "the URL is there; look at the check after the next pass"
  test_pass || fail "the URL is there, but the pass failed (above)"
  said=$(journalctl -u "$candles_unit" --since "@$pass_since" --no-pager -o cat || true)
  # Cada check tiene su línea en el journal, o una sola si aún no hay URL de las velas (main.rs).
  if [[ $which == extras ]]; then
    if grep -qF 'healthcheck of the candles: no hc-ping.com URL' <<< "$said"; then
      echo "WARNING: the candles have no URL yet: their failures go to this check too"
    else
      name="healthcheck of meta, fees and funding"
    fi
  fi
  if ! grep -qxF "$name: pinged" <<< "$said"; then
    fail "the URL is there, but its check got no good ping (above, \"$name\")"
  fi
  echo "ok: pinged. Look at the $which check in Healthchecks.io: it has to be green (up)"
}

case ${1:-} in
  status)
    # Root leería dentro de las carpetas de los grabadores.
    [[ $EUID -ne 0 ]] || fail "status goes as ops, not as root"
    status
    ;;
  check)
    [[ $EUID -eq 0 ]] || fail "run it as root"
    check_jails
    ;;
  healthcheck)
    [[ $EUID -eq 0 ]] || fail "run it as root"
    healthcheck "${2:-}"
    ;;
  *) fail "unknown order: status, check or healthcheck candles|extras|mark" ;;
esac
