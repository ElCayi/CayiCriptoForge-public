#!/usr/bin/env bash
# Desinstala los grabadores de Hyperliquid (velas y mark) del servidor. Corre como root, y lo
# lanza scripts/deploy-hl-recorder.sh desde el PC (docs/servidor.md).
#
#   uninstall.sh          # quita el timer, las unidades, el código y el usuario hl-recorder
#   uninstall.sh --purge --pc-marks LISTA  # además borra los datos y las URL de Healthchecks.io
#   uninstall.sh --purge --lose-unpulled-marks
#
# El mark solo vive aquí: --purge se niega si en marks/ o marks-tmp/ hay algo que no esté en el PC
# con el mismo nombre y sha256 (LISTA, como la da `sha256sum`, con rutas `marks/<nombre>`; la
# manda scripts/deploy-hl-recorder.sh), salvo con --lose-unpulled-marks.
#
# Con el grabador del mark parado, sella lo que haya quedado en marks-tmp/ (si al pararse no
# pudo), con su propio código y como su usuario: lo de marks-tmp/ no lo trae el PC.
#
# Sin --purge, los datos se quedan en /var/lib/hl-recorder, de root y legibles por ops: son
# irrecuperables si aún no se han traído al PC. Pasan a root para que no queden a nombre de un UID
# sin usuario, que otro usuario de sistema creado después podría recibir. Al reinstalar, systemd se
# los devuelve a hl-recorder (StateDirectory=).
set -euo pipefail

base=/opt/hl-recorder
units=/etc/systemd/system
state=/var/lib/hl-recorder
config=/etc/hl-recorder # las URL de Healthchecks.io: se quedan para reinstalar, salvo con --purge
stamp=/var/lib/systemd/timers/stamp-hl-recorder.timer
service_user=hl-recorder
mark=hl-mark-recorder.service

purge=0 pc_marks= lose_marks=0
while (($#)); do
  case $1 in
    --purge) purge=1 ;;
    --pc-marks)
      if (($# < 2)); then
        echo "uninstall: --pc-marks needs a file" >&2
        exit 2
      fi
      pc_marks=$2 && shift
      ;;
    --lose-unpulled-marks) lose_marks=1 ;;
    *)
      echo "uninstall: unknown argument $1 (only --purge, --pc-marks, --lose-unpulled-marks)" >&2
      exit 2
      ;;
  esac
  shift
done
if ((purge && !lose_marks)) && [[ -z $pc_marks ]]; then
  echo "uninstall: --purge needs --pc-marks (what the PC has) or --lose-unpulled-marks" >&2
  exit 2
fi
if ((!purge)) && [[ -n $pc_marks || $lose_marks == 1 ]]; then
  echo "uninstall: --pc-marks and --lose-unpulled-marks go with --purge" >&2
  exit 2
fi
if [[ $EUID -ne 0 ]]; then
  echo "uninstall: run it as root" >&2
  exit 1
fi

# Lo que hay en marks/ y marks-tmp/ de $1 que no está en la lista $2 del PC con el mismo nombre
# y sha256, como lo da `sha256sum` y ordenado. Lo de marks-tmp/ nunca está en el PC.
unpulled_marks() {
  local dirs=() dir
  for dir in marks marks-tmp; do
    if [[ -d $1/$dir ]]; then dirs+=("$dir"); fi
  done
  if ((${#dirs[@]})); then
    (cd "$1" && find "${dirs[@]}" -xdev -type f -print0 | xargs -0 -r sha256sum --) \
      | LC_ALL=C sort | LC_ALL=C comm -23 - <(LC_ALL=C sort -u "$2")
  fi
}

timer_was=$(systemctl is-enabled hl-recorder.timer 2> /dev/null || true)
mark_was=$(systemctl is-enabled "$mark" 2> /dev/null || true)
systemctl disable --now hl-recorder.timer > /dev/null 2>&1 || true
systemctl stop hl-recorder.service > /dev/null 2>&1 || true
# Al pararse, el del mark sella la hora en curso.
systemctl disable --now "$mark" > /dev/null 2>&1 || true
# Si no sigue: el timer y el grabador del mark vuelven a como estaban, sin tocar nada más.
give_up() {
  if [[ $timer_was == enabled ]]; then systemctl enable --now hl-recorder.timer; fi
  if [[ $mark_was == enabled ]]; then systemctl enable --now "$mark"; fi
  exit 1
}
# Un hardlink en $state es otro nombre de un archivo que puede estar fuera: cambiarle el dueño lo
# cambiaría también allí. Si hay alguno, no se toca nada más (los servicios ya están parados, así
# que no aparecen nuevos).
if ((!purge)) && [[ -d $state ]]; then
  linked=$(find "$state" -xdev -type f -links +1 -print)
  if [[ -n $linked ]]; then
    echo "uninstall: files with more than one hard link in $state; nothing removed:" >&2
    echo "$linked" >&2
    give_up
  fi
fi
# Como hl-recorder y no como root: marks-tmp/ es suyo, y root escribiendo en una carpeta de otro
# podría seguir un enlace que este haya plantado. Desde /, que runuser se queda en la carpeta de
# root, que hl-recorder no puede abrir.
recorder_code=$base/current/hl_mark_recorder.py
if [[ -n $(find "$state/marks-tmp" -mindepth 1 -print -quit 2> /dev/null) ]]; then
  if [[ -f $recorder_code ]] && id -u "$service_user" > /dev/null 2>&1; then
    (cd / && runuser -u "$service_user" -- python3 -I "$recorder_code" --dir "$state" --seal) \
      || echo "uninstall: could not seal what is left in $state/marks-tmp" >&2
  fi
  if [[ -n $(find "$state/marks-tmp" -mindepth 1 -print -quit) ]]; then
    echo "WARNING: $state/marks-tmp is not empty, and the PC never pulls it; uninstall --purge" \
      "will refuse while it is there (or lose it with --lose-unpulled-marks):" >&2
    ls -l "$state/marks-tmp" >&2
  fi
fi
# Con los servicios parados y lo que quedaba sellado, no aparece nada nuevo: lo que se compara es
# lo que se borraría.
if ((purge && lose_marks)) && [[ -d $state ]]; then
  lost=$(find "$state/marks" "$state/marks-tmp" -xdev -type f 2> /dev/null | LC_ALL=C sort || true)
  if [[ -n $lost ]]; then
    echo "uninstall: --lose-unpulled-marks: deleting $(wc -l <<< "$lost") mark files without" \
      "comparing them with the PC, from $(basename "$(head -n 1 <<< "$lost")") to" \
      "$(basename "$(tail -n 1 <<< "$lost")")"
  fi
elif ((purge)) && [[ -d $state ]]; then
  if ! unpulled=$(unpulled_marks "$state" "$pc_marks"); then
    echo "uninstall: cannot compare the mark with the PC's copy; nothing removed" >&2
    give_up
  fi
  if [[ -n $unpulled ]]; then
    echo "uninstall: not purging: $(wc -l <<< "$unpulled") mark files here are not on the PC" \
      "(same name and sha256), and they have no other copy; nothing removed:" >&2
    # sed, no head: head podría matar a cut con SIGPIPE, y pipefail saldría sin give_up.
    cut -c 67- <<< "$unpulled" | sed -n 1,20p >&2
    echo "Run deploy-hl-recorder.sh uninstall (without --purge: it seals the current hour)," \
      "then record-hyperliquid.sh --pull, then uninstall --purge again. To lose them," \
      "uninstall --purge --lose-unpulled-marks." >&2
    give_up
  fi
fi
# El stamp guarda la última ejecución para Persistent=true: sin borrarlo, una reinstalación
# heredaría la fecha de la anterior.
rm -f "$units/hl-recorder.service" "$units/hl-recorder.timer" "$units/$mark" "$stamp"
systemctl daemon-reload
systemctl reset-failed hl-recorder.service hl-recorder.timer "$mark" > /dev/null 2>&1 || true
rm -rf "$base"
if ((purge)); then
  rm -rf "$state" "$config"
elif [[ -d $state ]]; then
  # -h: un symlink se cambia a sí mismo, no lo que señala; -xdev: no sale de este disco.
  find "$state" -xdev -exec chown -h root:root {} +
fi
if id -u "$service_user" > /dev/null 2>&1; then userdel "$service_user"; fi
if getent group "$service_user" > /dev/null; then groupdel "$service_user"; fi

# Se comprueba lo que quedó, no se supone.
left=0
if [[ -n $(systemctl list-unit-files 'hl-recorder.*' "$mark" --no-legend 2> /dev/null) ]]; then
  echo "STILL THERE: units" >&2
  systemctl list-unit-files 'hl-recorder.*' "$mark" --no-pager >&2
  left=1
fi
for path in "$base" "$units/hl-recorder.service" "$units/hl-recorder.timer" "$units/$mark" \
  "$stamp"; do
  if [[ -e $path ]]; then
    echo "STILL THERE: $path" >&2
    left=1
  fi
done
if id -u "$service_user" > /dev/null 2>&1 || getent group "$service_user" > /dev/null; then
  echo "STILL THERE: user or group $service_user" >&2
  left=1
fi
if ((purge)); then
  for path in "$state" "$config"; do
    if [[ -e $path ]]; then
      echo "STILL THERE: $path" >&2
      left=1
    fi
  done
elif [[ -d $state ]]; then
  if [[ -n $(find "$state" ! -user root -print -quit) ]]; then
    echo "STILL THERE: files in $state not owned by root" >&2
    left=1
  fi
  echo "kept: $state ($(du -sh "$state" | cut -f1), owned by root)"
fi
if ((left)); then
  exit 1
fi
echo "uninstalled: no timer, units, code or user left (mark recorder included)"
