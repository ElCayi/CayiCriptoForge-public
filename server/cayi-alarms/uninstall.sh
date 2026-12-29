#!/usr/bin/env bash
# Desinstala las alarmas en vivo del servidor: timers, unidades, código, venvs y usuarios. La
# reserva de memoria de sshd es del host y se queda (docs/servidor.md, "Puesta a punto de un
# servidor nuevo (Debian 13)"). Corre como root; lo lanza scripts/deploy-alarms.sh desde el PC
# (docs/servidor.md, "Las alarmas").
#
#   uninstall.sh            # deja los datos (/var/lib/cayi-alarms, de root) y las credenciales
#   uninstall.sh --purge    # además borra los datos y /etc/cayi-alarms y /etc/cayi-notify
#
# Sin --purge, los datos pasan a root, para que no queden a nombre de un UID sin usuario que otro
# usuario de sistema creado después podría recibir; install.sh se los devuelve a sus dueños.
# Comprueba al final que no queda nada de lo que quita, y sale con 1 si queda algo.
set -euo pipefail
# Con la conexión cortada, escribir daría SIGPIPE, que mata bash sin deshacer lo que esté a medias.
# Ignorado, la escritura falla y el script sale por su trampa (como install.sh).
trap '' PIPE
# shellcheck source=server/cayi-alarms/checks.sh
source "$(dirname "${BASH_SOURCE[0]}")/checks.sh" # viaja con él (deploy-alarms.sh)

base=/opt/cayi-alarms
units=/etc/systemd/system
state=/var/lib/cayi-alarms
etc_dirs=(/etc/cayi-alarms /etc/cayi-notify)
stamp=/var/lib/systemd/timers/stamp-cayi-alarms-prune.timer
units_installed=(cayi-alarms-fetch.service cayi-alarms.service cayi-alarms.timer
  cayi-alarms-prune.service cayi-alarms-prune.timer cayi-notify.service)
timers=(cayi-alarms.timer cayi-alarms-prune.timer)
users=(cayi-notify cayi-alarms-fetch cayi-alarms) # el repartidor antes: tiene el grupo del vivo
groups=(cayi-notify cayi-alarms)

purge=0
case ${1:-} in
  "") ;;
  --purge) purge=1 ;;
  *)
    echo "uninstall: unknown argument $1 (only --purge)" >&2
    exit 2
    ;;
esac
if [[ $EUID -ne 0 ]]; then
  echo "uninstall: run it as root" >&2
  exit 1
fi

declare -A was
for u in "${timers[@]}" cayi-notify.service; do
  was[$u]=$(systemctl is-enabled "$u" 2> /dev/null || true)
done
# Hasta que se empieza a quitar, salir por donde sea (también con la conexión cortada) deja los
# timers y el repartidor como estaban.
as_it_was() {
  trap - EXIT
  set +e
  for u in "${timers[@]}" cayi-notify.service; do
    if [[ ${was[$u]} == enabled ]]; then systemctl enable --now "$u"; fi
  done
}
trap 'as_it_was; exit 1' EXIT
systemctl disable --now "${timers[@]}" > /dev/null 2>&1 || true
# Sin timers, el ciclo en marcha, si lo hay, acaba (hasta su TimeoutStartSec, 5 min). Si no, se
# corta: el vivo lo aguanta (el siguiente sigue desde su cursor), y se dice.
wait_idle 330 || echo "uninstall: stopping it anyway; the live resumes from its cursor" >&2
systemctl disable --now "${units_installed[@]}" > /dev/null 2>&1 || true

# Un hardlink en $state es otro nombre de un archivo que puede estar fuera: cambiarle el dueño lo
# cambiaría también allí. Si hay alguno, todo vuelve a como estaba y no se quita nada.
if ((!purge)) && [[ -d $state ]]; then
  linked=$(find "$state" -xdev -type f -links +1 -print)
  if [[ -n $linked ]]; then
    echo "uninstall: files with more than one hard link in $state; nothing removed:" >&2
    echo "$linked" >&2
    exit 1
  fi
fi

trap - EXIT
rm -f "${units_installed[@]/#/$units/}" "$stamp"
systemctl daemon-reload
systemctl reset-failed "${units_installed[@]}" > /dev/null 2>&1 || true
rm -rf "$base"
if ((purge)); then
  rm -rf "$state" "${etc_dirs[@]}"
elif [[ -d $state ]]; then
  # -h: un symlink se cambia a sí mismo, no lo que señala; -xdev: no sale de este disco.
  find "$state" -xdev -exec chown -h root:root {} +
fi
if ((!purge)) && [[ -d /etc/cayi-notify ]]; then
  # routes.json era del grupo del repartidor, que se va: a root, como los datos.
  find /etc/cayi-notify -xdev -exec chown -h root:root {} +
fi
for u in "${users[@]}"; do
  if id -u "$u" > /dev/null 2>&1; then userdel "$u"; fi
done
for g in "${groups[@]}"; do
  if getent group "$g" > /dev/null; then groupdel "$g"; fi
done

# Se comprueba lo que quedó, no se supone.
left=0
still() {
  echo "STILL THERE: $1" >&2
  left=1
}
if [[ -n $(systemctl list-unit-files "${units_installed[@]}" --no-legend 2> /dev/null) ]]; then
  still "units: $(systemctl list-unit-files "${units_installed[@]}" --no-legend | tr '\n' ' ')"
fi
for path in "$base" "${units_installed[@]/#/$units/}" "$stamp"; do
  if [[ -e $path ]]; then still "$path"; fi
done
for u in "${users[@]}"; do
  if id -u "$u" > /dev/null 2>&1; then still "user $u"; fi
done
for g in "${groups[@]}"; do
  if getent group "$g" > /dev/null; then still "group $g"; fi
done
if ((purge)); then
  for path in "$state" "${etc_dirs[@]}"; do
    if [[ -e $path ]]; then still "$path"; fi
  done
elif [[ -d $state ]]; then
  if [[ -n $(find "$state" ! -user root -print -quit) ]]; then
    still "files in $state not owned by root"
  fi
  echo "kept: $state ($(du -sh "$state" | cut -f 1), owned by root) and ${etc_dirs[*]}"
fi
if ((left)); then
  exit 1
fi
echo "uninstalled: no timer, units, code or users left (the host's sshd reserve stays)"
