#!/usr/bin/env bash
# Instala, mira o desinstala los grabadores de Hyperliquid de north, las velas y el mark
# (docs/servidor.md, "Los grabadores de north"), siempre con el código de origin/main (lo ya revisado y
# subido), en una sola conexión ssh por orden: un toque de llave USB. Como root, menos `status`, que solo
# mira y entra como ops. Antes, `git fetch`.
#
#   scripts/deploy-recorders.sh --host north-root install     # instala o actualiza a origin/main
#   scripts/deploy-recorders.sh --host north-root status      # si graban, sin cambiar nada
#   scripts/deploy-recorders.sh --host north-root check       # prueba las jaulas desde dentro
#   scripts/deploy-recorders.sh --host north-root healthcheck candles|extras|mark
#                                                             # pide la URL de un check (sin eco)
#   scripts/deploy-recorders.sh --host north-root uninstall   # los quita; lo grabado se queda siempre
#
# `install` construye en el PC el binario (nix build) y lo manda con su sha256, en un tar con el código de
# server/cayi-recorder y las comprobaciones de las jaulas de server/cayi-alarms (sin las alarmas: ni las
# necesita ni las toca). La URL viaja por la entrada de ssh, nunca en un comando.
#
# `status` sale con 1 si algo no graba y con 3 si solo falta comprobar algo de las jaulas.

# Los comandos remotos se arman aquí a propósito: lo que va entre comillas simples ($d) lo expande el
# shell del servidor, y lo demás ya está comprobado.
# shellcheck disable=SC2016,SC2029
set -euo pipefail

admin=/opt/cayi-recorder/current/admin.sh
usage="usage: $0 --host <ssh alias of root> install | status | check |"
usage+=" healthcheck candles|extras|mark | uninstall"
wrong() {
  echo "$1" >&2
  exit 2
}
host='' words=()
while (($#)); do
  case $1 in
    --host)
      (($# >= 2)) || wrong "$usage"
      host=$2
      shift 2
      ;;
    *)
      words+=("$1")
      shift
      ;;
  esac
done
set -- "${words[@]}"
case "$*" in
  install | status | check | uninstall | "healthcheck candles" | "healthcheck extras" | "healthcheck mark") ;;
  *) wrong "$usage" ;;
esac
[[ -n $host ]] || wrong "deploy: which server? --host <alias of its root in ssh/config> (north-root)"
# Un alias de ssh/config: ni una opción de ssh ni nada con espacios. Acaba en -root: ops entra con el
# mismo sin él.
[[ $host =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,99}-root$ ]] \
  || wrong "deploy: '$host' is not the ssh alias of a root (<server>-root: north-root)"

confirm() { # pregunta, o sale
  local answer
  read -r -p "deploy: $1 [y/N] " answer || answer=
  [[ $answer == y ]] || {
    echo "deploy: cancelled; nothing changed"
    exit 1
  }
}

cd "$(dirname "$0")/.."
# shellcheck source=scripts/project-ssh.sh
source scripts/project-ssh.sh
# Antes de construir o de preguntar nada: sin la IP o la huella no se va a conectar.
project_ssh_ready "$host" || exit 1
main_commit() { # el commit de origin/main, comprobado: va dentro del comando remoto
  commit=$(git rev-parse --verify 'origin/main^{commit}')
  [[ $commit =~ ^[0-9a-f]{40}$ ]] || wrong "deploy: unexpected commit id $commit"
  git cat-file -e "$commit:server/cayi-recorder/install.sh" 2> /dev/null \
    || wrong "deploy: origin/main has no server/cayi-recorder/install.sh"
}
# Lo que viaja de ese commit.
sent=(server/cayi-recorder/{common,install,admin,uninstall}.sh
  server/cayi-recorder/{cayi-candles.service,cayi-candles.timer,cayi-mark.service}
  server/cayi-alarms/{checks,jails,jail-probe}.sh)

case $1 in
  install)
    main_commit
    echo "deploy: install from origin/main = $(git log -1 --format='%H %s (%cr)' "$commit")"
    work=$(mktemp -d)
    trap 'rm -rf "${work:?}"' EXIT
    mkdir "$work/src" "$work/send" "$work/send/build"
    git archive --format=tar "$commit" | tar -x -f - -C "$work/src"
    echo "deploy: building (nix build .#cayi-recorder; the first time, a few minutes)"
    # Del árbol de ese commit, en el sandbox de Nix (README de cayi-notify).
    out=$(nix build --no-link --print-out-paths "path:$work/src#cayi-recorder")
    install -m 0755 "$out/bin/cayi-recorder" "$work/send/build/cayi-recorder"
    (cd "$work/send/build" && sha256sum cayi-recorder > cayi-recorder.sha256)
    echo "deploy: $(sed 's/  / /' "$work/send/build/cayi-recorder.sha256")"
    (cd "$work/src" && cp --parents -t "$work/send" "${sent[@]}")
    # El PC no admite nada de north anterior a esa fecha: con una vieja, un servidor comprometido podría
    # rellenar con velas falsas lo que ya salió de la API (docs/datos.md, "Lo de north").
    since=$(sed -n '/^NORTH = /,/^)/s/.*since=pd.Timestamp("\([0-9-]*\)".*/\1/p' \
      "$work/src/src/cayiforge/data/servers.py")
    echo "deploy: this PC takes what north records since ${since:-?} (NORTH.since, in servers.py)"
    if [[ $since < $(date -u -d yesterday +%F) ]]; then
      echo "deploy: IF THIS IS THE FIRST INSTALL, answer N: that date has to be the day of the install" \
        "(a commit in main). To update, it is fine"
    fi
    echo "deploy: the first time it takes about 8 minutes on the server; to update, 2"
    confirm "install it on $host?"
    tar -c --owner=root:0 --group=root:0 -f - -C "$work/send" . \
      | project_ssh "$host" "$remote_unpack bash \"\$d/x/server/cayi-recorder/install.sh\" $commit \"\$d/x\""
    ;;

  status) project_ssh "${host%-root}" "bash $admin status" < /dev/null ;;

  check) project_ssh "$host" "bash $admin check" < /dev/null ;;

  healthcheck)
    read -r -s -p "deploy: paste the ping URL of the $2 check (it is not shown): " url || url=
    echo
    if [[ ! $url =~ ^https://hc-ping\.com/[A-Za-z0-9_/-]+$ ]]; then
      wrong "deploy: that is not an https://hc-ping.com/... URL; nothing changed"
    fi
    if [[ $2 == mark ]]; then
      confirm "write it on $host and restart the mark recorder (a few seconds without mark)?"
    else
      confirm "write it on $host and make a pass of the candles?"
    fi
    printf '%s\n' "$url" | project_ssh "$host" "bash $admin healthcheck $2"
    ;;

  uninstall)
    main_commit
    echo "deploy: uninstall.sh from origin/main = $(git log -1 --format='%H %s (%cr)' "$commit")"
    echo "deploy: from then on $host records nothing, and the mark that is not recorded does not exist." \
      "What it has recorded stays there"
    confirm "uninstall the recorders from $host?"
    git archive --format=tar "$commit" "${sent[@]}" \
      | project_ssh "$host" "$remote_unpack bash \"\$d/x/server/cayi-recorder/uninstall.sh\""
    ;;
esac
