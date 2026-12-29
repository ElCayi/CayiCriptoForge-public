#!/usr/bin/env bash
# Deja un servidor Debian 13 listo para instalar las alarmas (docs/servidor.md, "Puesta a punto de
# un servidor nuevo (Debian 13)"), con el server/host/setup.sh de origin/main: python3-venv, la
# swap en zram, el reinicio automático, sshd más cerrado y nada en el puerto 25. Entra como root.
# Antes, `git fetch`.
#
#   scripts/deploy-host.sh --host north-root check               # mira y dice, sin cambiar nada
#   scripts/deploy-host.sh --host north-root                     # hace lo que falte
#   scripts/deploy-host.sh --host north-root --reboot-at HH:MM   # y pone la hora del reinicio (Madrid)
#
# Cada conexión, un toque de llave USB: `check`, una; lo otro, una para aplicar y, si cambia sshd,
# otra que demuestra que se sigue entrando. Solo esa deja el cambio puesto: sin ella, el servidor
# lo deshace a los 5 minutos. Se puede repetir sin miedo: lo que ya está no se toca.
#
# Sale con 0 si todo está bien, 1 si queda algo (lo dice), 2 si no ha llegado a empezar.

# El comando remoto se arma aquí a propósito: $d lo expande el servidor, y lo demás ya está
# comprobado.
# shellcheck disable=SC2016,SC2029
set -euo pipefail

usage="usage: $0 --host <ssh alias of root> [check | --reboot-at HH:MM]"
host='' order=apply hour=''
wrong() {
  echo "$1" >&2
  exit 2
}
while (($#)); do
  case $1 in
    --host | --reboot-at)
      (($# >= 2)) || wrong "$usage"
      if [[ $1 == --host ]]; then host=$2; else hour=$2; fi
      shift 2
      ;;
    check)
      order=check
      shift
      ;;
    *) wrong "$usage" ;;
  esac
done
[[ -n $host ]] || wrong "deploy: which server? --host <alias of its root in ssh/config> (north-root)"
[[ $host =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$ ]] || wrong "deploy: '$host' is not an ssh host alias"
if [[ -n $hour ]]; then
  [[ $order == apply ]] || wrong "$usage"
  [[ $hour =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] \
    || wrong "deploy: '$hour' is not an hour: --reboot-at HH:MM, in Madrid"
fi

confirm() { # pregunta: 0 si contesta y
  local answer
  read -r -p "deploy: $1 [y/N] " answer || answer=
  [[ $answer == y ]]
}

cd "$(dirname "$0")/.."
# shellcheck source=scripts/project-ssh.sh
source scripts/project-ssh.sh
project_ssh_ready "$host" || exit 2
commit=$(git rev-parse --verify 'origin/main^{commit}')
[[ $commit =~ ^[0-9a-f]{40}$ ]] || wrong "deploy: unexpected commit id $commit"
git cat-file -e "$commit:server/host/setup.sh" 2> /dev/null \
  || wrong "deploy: origin/main has no server/host/setup.sh"

# Una conexión: manda server/host del commit y ejecuta su setup.sh. El código, el de setup.sh, o 255
# si ssh no entró o se cortó.
remote_setup() { # orden y argumentos, ya comprobados
  local codes
  set +e
  git archive --format=tar "$commit" server/host \
    | project_ssh "$host" "$remote_unpack bash \"\$d/x/server/host/setup.sh\" $*"
  codes=("${PIPESTATUS[@]}")
  set -e
  return "${codes[1]}"
}
again="scripts/deploy-host.sh --host $host"

echo "deploy: server/host from origin/main = $(git log -1 --format='%H %s (%cr)' "$commit")"
if [[ $order == check ]]; then
  echo "deploy: one connection to $host, one touch. It only looks"
  rc=0
  remote_setup check || rc=$?
  if ((rc == 255)); then echo "deploy: could not get in, or the connection was cut" >&2; fi
  if ((rc > 2)); then rc=1; fi
  exit "$rc"
fi

cat << TEXT
deploy: what it does on $host, and only what is missing:
  - installs python3-venv and systemd-zram-generator, and turns on the compressed swap
  - keeps the system log for a year, up to 4 GB
  - the automatic reboot: ${hour:-no hour given, so it stays as it is}${hour:+ in Madrid, only if a new kernel is waiting}
  - removes exim4 (port 25), if nothing else goes with it
  - sshd: a touch with every FIDO key, only .ssh/authorized_keys, no X11. It never touches the keys
deploy: touches: one now. If sshd changes, another one right after, within 5 minutes: it proves that
  you can still get in, and without it the server goes back by itself. Stay close to the key.
deploy: to see first what is there, without changing anything: $again check
TEXT
if ! confirm "go ahead on $host?"; then
  echo "deploy: cancelled"
  exit 1
fi
rc=0
remote_setup "apply${hour:+ --reboot-at $hour}" || rc=$?
case $rc in
  0 | 1 | 2) ;;
  10)
    limit=$(date -d '+5 minutes' +%H:%M)
    echo "deploy: now the second touch: a new connection, to prove that you can still get in"
    while true; do
      rc=0
      remote_setup confirm || rc=$?
      ((rc == 255)) || break
      echo "deploy: the new connection did not get in, or was cut. NOT confirmed as far as this PC" \
        "knows: if it is not, $host puts sshd back as it was by itself, before $limit"
      confirm "try again (another touch)?" || break
    done
    if ((rc != 0)); then
      echo "deploy: unless it says above that the change of sshd stays, it is NOT confirmed: $host puts" \
        "it back as it was by itself, in 5 minutes at most. The other changes stay"
    fi
    ;;
  255)
    echo "deploy: could not get in, or the connection was cut. What was done stays; if sshd had" \
      "changed, $host puts it back as it was by itself, in 5 minutes at most"
    ;;
  *) echo "deploy: setup.sh ended in an unexpected way (exit $rc)" ;;
esac
if ((rc == 0)); then
  echo "deploy: nothing left to do on $host. To look again, without changing anything: $again check"
else
  echo "deploy: NOT finished. Run it again to do what is left: $again${hour:+ --reboot-at $hour}"
  echo "deploy: to see how it is, without changing anything: $again check"
fi
if ((rc > 2)); then rc=1; fi
exit "$rc"
