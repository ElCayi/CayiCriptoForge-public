#!/usr/bin/env bash
# Deja sshd como estaba antes de setup.sh. Lo lanza cayi-sshd-undo.timer a los 5 minutos si ninguna
# conexión nueva lo ha confirmado, o setup.sh si algo no cuadra antes. Es una copia en
# /var/lib/cayi-host/sshd-undo, junto al archivo de antes: no depende de la conexión ni del temporal
# del despliegue. Si falla, sale con 1 sin quitar el temporizador, y systemd lo repite cada 30 s.
set -uo pipefail

store=/var/lib/cayi-host
undo=$store/sshd-undo
conf=/etc/ssh/sshd_config.d/00-hardening.conf
units=/etc/systemd/system

main() {
  local before=${conf%/*}/.00-hardening.conf.before
  if [[ ! -f $undo/saved.conf ]]; then
    echo "undo: there is no saved sshd file in $undo: nothing to undo"
    return 0
  fi
  # Lo que hubiera ahora, por si alguien lo había cambiado a mano mientras tanto.
  cp -p "$conf" "$undo/replaced.conf" || true
  # La copia ya está en su carpeta desde antes del cambio: con el disco lleno, un mv sigue valiendo. Si
  # falta, ya se puso en un intento anterior o no es igual (un apagón pudo dejarla vacía), la otra.
  if cmp -s "$undo/saved.conf" "$before"; then
    mv -T "$before" "$conf" || return 1
  elif ! cmp -s "$undo/saved.conf" "$conf"; then
    cp -p "$undo/saved.conf" "$before" && mv -T "$before" "$conf" || return 1
  fi
  # Con sshd en marcha, reload: comprueba los archivos antes, no corta a nadie y, si fallara, el que
  # corre sigue como está. Con sshd parado, lo arranca.
  systemctl reload-or-restart ssh.service || return 1
  # Si no se deja quitar, no pasa nada: la próxima vez no encontrará qué deshacer.
  systemctl disable --now cayi-sshd-undo.timer || true
  date +%s > "$undo/undone-at" || true
  rm -rf "$store/sshd-undone"
  mv -T "$undo" "$store/sshd-undone" || return 1
  rm -f "$units/cayi-sshd-undo.timer" "$units/cayi-sshd-undo.service"
  systemctl daemon-reload || true
  echo "undo: sshd is back to how it was"
}
main
exit
