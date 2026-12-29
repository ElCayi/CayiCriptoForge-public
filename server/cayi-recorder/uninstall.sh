#!/usr/bin/env bash
# Desinstala los grabadores de Hyperliquid del servidor: unidades, código y usuarios. **Nunca borra lo
# grabado** (/var/lib/hl-recorder), que pasa a root y se sigue leyendo igual, ni las URL de los checks
# (/etc/cayi-recorder). Corre como root; lo lanza scripts/deploy-recorders.sh (docs/servidor.md, "Los
# grabadores de north").
#
# Los datos pasan a root para que no queden a nombre de un UID sin usuario, que otro creado después
# podría recibir; install.sh se los devuelve a sus dueños. Comprueba al final que no queda nada de lo que
# quita, y sale con 1 si queda algo.
set -euo pipefail
umask 022
# Con la conexión cortada, escribir daría SIGPIPE, que mata bash sin deshacer lo que esté a medias.
# Ignorado, la escritura falla y el script sale por su trampa.
trap '' PIPE
# shellcheck source=server/cayi-recorder/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

if [[ $EUID -ne 0 ]]; then
  echo "uninstall: run it as root" >&2
  exit 1
fi
if (($#)); then
  echo "uninstall: it takes no arguments; what was recorded is never deleted" >&2
  exit 2
fi
# Antes de tocar nada: en SOUTH la carpeta de los datos es de los grabadores de Python, que siguen en
# marcha, y pasarla a root los pararía.
if python_recorders; then
  echo "uninstall: the old recorders, in Python, are on this server: it is not the one for these." \
    "Nothing changed" >&2
  exit 1
fi
something=0
for path in "$base" "${units_installed[@]/#/$units/}"; do
  if [[ -e $path ]]; then something=1; fi
done
for u in "$candles_user" "$mark_user"; do # los que deja un uninstall cortado a medias
  if id -u "$u" > /dev/null 2>&1; then something=1; fi
done
if ((!something)); then
  echo "uninstall: these recorders are not on this server. Nothing changed" >&2
  exit 1
fi
take_lock || {
  echo "uninstall: an install or a healthcheck of the recorders is running" >&2
  exit 1
}

timer_was=$(systemctl is-enabled "$timer_unit" 2> /dev/null || true)
mark_was=$(systemctl is-enabled "$mark_unit" 2> /dev/null || true)
# Hasta que se empieza a quitar, salir por donde sea deja los grabadores como estaban.
as_it_was() {
  trap - EXIT
  set +e
  if [[ $timer_was == enabled ]]; then systemctl enable --now "$timer_unit"; fi
  if [[ $mark_was == enabled ]]; then systemctl enable --now "$mark_unit"; fi
  echo "uninstall: nothing removed; the recorders are as they were" >&2
}
trap 'as_it_was; exit 1' EXIT
# Una pasada cortada no pierde nada, y el mark sella la hora al pararse.
systemctl disable --now "$timer_unit" "$mark_unit" > /dev/null 2>&1 || true
systemctl stop "$candles_unit" > /dev/null 2>&1 || true
# Con uno en marcha, quitarle la unidad y los datos lo rompería sin pararlo.
for u in "$candles_unit" "$mark_unit"; do
  now=$(systemctl show -p ActiveState --value "$u" || true)
  if [[ $now != inactive && $now != failed ]]; then
    echo "uninstall: systemd did not stop $u (${now:-it does not say how it is})" >&2
    exit 1
  fi
done

# Lo que el mark no pudiera sellar al pararse se sella ahora: --pull nunca trae marks-tmp/.
if [[ -x $base/current/cayi-recorder ]] && id -u "$mark_user" > /dev/null 2>&1; then
  as_user "$mark_user" "$base/current/cayi-recorder" mark --dir "$state" --seal \
    || echo "WARNING: something of the mark could not be sealed (above)" >&2
fi
unsealed=$(find "$state/marks-tmp" -maxdepth 1 -name '*.jsonl*' -printf '%f\n' 2> /dev/null || true)
if [[ -n $unsealed ]]; then
  echo "WARNING: hours of the mark NOT sealed: they stay in $state/marks-tmp, and --pull does not" \
    "bring them:"$'\n'"$unsealed" >&2
fi
# Un hardlink es otro nombre de un archivo que puede estar fuera: cambiarle el dueño lo cambiaría
# también allí.
if [[ -d $state ]]; then
  linked=$(find "$state" -xdev -type f -links +1 -print)
  if [[ -n $linked ]]; then
    echo "uninstall: files with more than one hard link in $state:" >&2
    echo "$linked" >&2
    exit 1
  fi
fi

trap - EXIT
for u in "${units_installed[@]}"; do rm -f -- "${units:?}/${u:?}"; done
systemctl daemon-reload
systemctl reset-failed "${units_installed[@]}" > /dev/null 2>&1 || true
# -h: un symlink se cambia a sí mismo, no lo que señala; -xdev: no sale de este disco.
if [[ -d $state ]]; then find "$state" -xdev -exec chown -h root:root {} +; fi
rm -rf /opt/cayi-recorder
for u in "$candles_user" "$mark_user"; do
  if id -u "$u" > /dev/null 2>&1; then userdel "$u"; fi
done

# Se comprueba lo que quedó, no se supone.
left=0
still() {
  echo "STILL THERE: $1" >&2
  left=1
}
for path in "$base" "${units_installed[@]/#/$units/}"; do
  if [[ -e $path ]]; then still "$path"; fi
done
for u in "${units_installed[@]}"; do
  if systemctl is-active --quiet "$u"; then still "$u, running"; fi
done
for u in "$candles_user" "$mark_user"; do
  if id -u "$u" > /dev/null 2>&1; then still "user $u"; fi
  if getent group "$u" > /dev/null; then still "group $u"; fi
done
if [[ -d $state ]]; then
  if [[ -n $(find "$state" ! -user root -print -quit) ]]; then still "files in $state not owned by root"; fi
  echo "kept: $state ($(du -sh "$state" | cut -f 1), now of root) and $etc"
fi
if ((left)); then exit 1; fi
echo "uninstalled: no units, code or users left"
