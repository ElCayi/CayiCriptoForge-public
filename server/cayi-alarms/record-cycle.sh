#!/usr/bin/env bash
# Apunta cómo acabó un ciclo del vivo de las alarmas: es el ExecStopPost= de cayi-alarms.service,
# que corre aunque el vivo muera (un error, un OOM, el timeout). Lo lee la siguiente pasada de
# fetch.sh, que tiene red, para el ping de Healthchecks; el vivo no la tiene. Con --start es su
# ExecStartPre=: apunta cuándo empezó, para que una instalación sepa que el ciclo que mide empezó
# después de conmutar (checks.sh, cycle_outcome), y no es uno que ya corría.
#
#   record-cycle.sh --start [STATE]   # escribe STATE/live/.cycle-start
#   record-cycle.sh [STATE]           # STATE: /var/lib/cayi-alarms; escribe STATE/live/last-cycle
#
# Una línea: la hora (s desde 1970), $SERVICE_RESULT, $EXIT_CODE y $EXIT_STATUS (los pone systemd),
# el pico de memoria del ciclo en bytes (memory.peak de su cgroup, que dura hasta aquí; cuenta
# también la caché de las bibliotecas del venv que leyó, que MemoryHigh recupera antes de frenar),
# cuántas veces llegó a MemoryMax (`max` de memory.events: eso sí es pasarse del techo) y la hora
# a la que empezó (0 si no se sabe).
set -euo pipefail
umask 027

if [[ ${1:-} == --start ]]; then
  live=${2:-/var/lib/cayi-alarms}/live
  date +%s > "$live/.cycle-start.new"
  mv -f -- "$live/.cycle-start.new" "$live/.cycle-start"
  exit 0
fi
live=${1:-/var/lib/cayi-alarms}/live
clean() { # solo lo que admite fetch.sh al leerla
  local value=${1:-unknown}
  [[ $value =~ ^[A-Za-z0-9-]{1,16}$ ]] || value=unknown
  printf '%s' "$value"
}
result=${SERVICE_RESULT:-unknown}
[[ $result =~ ^[a-z-]{1,32}$ ]] || result=unknown
code=$(clean "${EXIT_CODE:-}")
[[ $code =~ ^[a-z-]+$ ]] || code=unknown
peak=0 at_max=0 started=0
cgroup=$(sed -n 's/^0:://p' /proc/self/cgroup)
if [[ -n $cgroup && -r /sys/fs/cgroup$cgroup/memory.peak ]]; then
  peak=$(< "/sys/fs/cgroup$cgroup/memory.peak")
  [[ $peak =~ ^[0-9]{1,15}$ ]] || peak=0
  at_max=$(sed -n 's/^max \([0-9]\{1,15\}\)$/\1/p' "/sys/fs/cgroup$cgroup/memory.events")
  [[ $at_max =~ ^[0-9]+$ ]] || at_max=0
fi
if [[ -f $live/.cycle-start && ! -L $live/.cycle-start ]]; then
  started=$(head -c 16 -- "$live/.cycle-start")
  [[ $started =~ ^[0-9]{1,12}$ ]] || started=0
fi
rm -f -- "$live/.cycle-start"
printf '%s %s %s %s %s %s %s\n' "$(date +%s)" "$result" "$code" "$(clean "${EXIT_STATUS:-}")" \
  "$peak" "$at_max" "$started" > "$live/.last-cycle.new"
mv -f -- "$live/.last-cycle.new" "$live/last-cycle"
