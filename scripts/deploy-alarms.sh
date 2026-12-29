#!/usr/bin/env bash
# Instala, configura, opera o desinstala las alarmas en vivo en el servidor (docs/servidor.md,
# "Las alarmas"), siempre con el código de origin/main (lo ya revisado y subido), en una sola
# conexión ssh por orden: un toque de llave USB. Como root, menos `status` y `pull-state`, que solo
# miran y entran como ops. Antes, `git fetch`. Cada orden, con
# `--host <alias>` (abajo):
#
#   scripts/deploy-alarms.sh install                   # instala o actualiza el commit de origin/main
#   scripts/deploy-alarms.sh configs                    # solo los configs de alarmas de origin/main
#   scripts/deploy-alarms.sh rearm <nombre>             # reactiva una alarma "una vez"
#   scripts/deploy-alarms.sh routes                     # pide los ids de Telegram y pone routes.json
#   scripts/deploy-alarms.sh telegram-token             # pide el token del bot (sin eco)
#   scripts/deploy-alarms.sh healthcheck alarms|notify  # pide la URL de un check (sin eco)
#   scripts/deploy-alarms.sh email-credentials          # pide la cuenta de correo (la contraseña,
#                                                       # sin eco): los avisos, también por correo
#   scripts/deploy-alarms.sh email-off                  # quita el correo; Telegram sigue igual
#   scripts/deploy-alarms.sh status [--root]            # cómo está todo, sin cambiar nada; con
#                                                       # --root, también lo que suena sin confirmar, y
#                                                       # prueba las jaulas que falten: eso sí crea
#                                                       # unidades de prueba, que borra al acabar.
#                                                       # Sale con 3 si falta comprobar una jaula
#   scripts/deploy-alarms.sh check                      # prueba las jaulas desde dentro
#   scripts/deploy-alarms.sh test                       # un aviso de prueba, sin sonido, al chat (y
#                                                       # al correo, si está puesto)
#   scripts/deploy-alarms.sh pull-state <carpeta>       # trae al PC la copia del vivo para parity
#   scripts/deploy-alarms.sh uninstall [--purge]
#
# `install` construye en el PC lo que el servidor no compila: requirements.txt y manifest.txt (de
# uv.lock, con scripts/alarms_requirements.py), la rueda de cayiforge y el binario de cayi-notify
# (nix build), cada uno con su sha256, y lo manda en un tar con el código de server/cayi-alarms,
# los scripts de cayi-notify y configs/alarms; en el servidor, install.sh.
#
# El servidor no tiene valor por defecto: es el alias de ssh de su root (de ssh/config, el del
# repo: scripts/project-ssh.sh), con
# `--host <alias>` o en $CAYI_ALARMS_ROOT_HOST; si están los dos, manda `--host`. Sin ninguno, se
# niega antes de conectar. El de ops es el mismo sin `-root` (north-root, north). Lo secreto (el
# token, las URL, la contraseña del correo) se pide sin eco; eso y lo privado
# (los ids de Telegram, las direcciones de correo) viajan por la entrada de ssh, nunca en un
# comando: no quedan en ningún historial ni en /proc.

# Los comandos remotos se arman aquí a propósito: lo que va entre comillas simples ($d) lo expande
# el shell del servidor, y lo demás (el commit, el nombre) ya está comprobado.
# shellcheck disable=SC2016,SC2029
set -euo pipefail

admin=/opt/cayi-alarms/current/admin.sh
usage="usage: $0 [--host <ssh alias of root>] install | configs | rearm <name> | routes |"
usage+=" telegram-token | healthcheck alarms|notify | email-credentials | email-off | status [--root] | check | test | pull-state <dir> |"
usage+=" uninstall [--purge]"

# --host <alias> (o --host=<alias>), en cualquier sitio; lo demás, la orden y sus argumentos.
host=${CAYI_ALARMS_ROOT_HOST:-}
words=()
while (($#)); do
  case $1 in
    --host)
      if (($# < 2)); then
        echo "$usage" >&2
        exit 2
      fi
      host=$2
      shift 2
      ;;
    --host=*)
      host=${1#--host=}
      shift
      ;;
    *)
      words+=("$1")
      shift
      ;;
  esac
done
set -- "${words[@]}"
if [[ -z $host ]]; then
  echo "deploy: which server? Give the ssh alias of its root (from ssh/config) with" \
    "--host <alias> or CAYI_ALARMS_ROOT_HOST=<alias> (the alarms' VPS: north-root)" >&2
  exit 2
fi
# Un alias de ssh/config: ni una opción de ssh ni nada con espacios.
if [[ ! $host =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$ ]]; then
  echo "deploy: '$host' is not an ssh host alias" >&2
  exit 2
fi

ops_host() { # el alias de ops: el de root sin `-root`
  if [[ $host != ?*-root ]]; then
    echo "deploy: this order enters as ops, and '$host' does not end in -root: give the alias of" \
      "root, <server>-root, and ops enters as <server>" >&2
    exit 2
  fi
  echo "${host%-root}"
}
confirm() { # pregunta, o sale
  local answer
  read -r -p "deploy: $1 [y/N] " answer || answer=
  [[ $answer == y ]] || {
    echo "deploy: cancelled"
    exit 1
  }
}
main_commit() { # el commit de origin/main, comprobado: va dentro del comando remoto
  local commit
  commit=$(git rev-parse --verify 'origin/main^{commit}')
  if [[ ! $commit =~ ^[0-9a-f]{40}$ ]]; then
    echo "deploy: unexpected commit id $commit" >&2
    exit 1
  fi
  git ls-tree --name-only "$commit" server/cayi-alarms/ | grep -q install.sh \
    || { echo "deploy: origin/main has no server/cayi-alarms" >&2; exit 1; }
  echo "$commit"
}

cd "$(dirname "$0")/.."
# shellcheck source=scripts/project-ssh.sh
source scripts/project-ssh.sh
# Antes de construir o de preguntar nada: sin la IP o la huella no se va a conectar.
project_ssh_ready "$host" || exit 1
case ${1:-} in
  install)
    commit=$(main_commit)
    echo "deploy: install from origin/main = $(git log -1 --format='%H %s (%cr)' "$commit")"
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    mkdir "$work/src" "$work/send" "$work/send/build" "$work/wheel"
    git archive --format=tar "$commit" | tar -x -f - -C "$work/src"
    build=$work/send/build
    echo "deploy: building (uv export, the cayiforge wheel, nix build .#cayi-notify)"
    (cd "$work/src" && uv export --frozen --no-default-groups --no-emit-project \
      --format requirements-txt --quiet --output-file "$work/export.txt")
    uv build --quiet --wheel --out-dir "$work/wheel" "$work/src"
    wheels=("$work"/wheel/cayiforge-*-py3-none-any.whl)
    if ((${#wheels[@]} != 1)) || [[ ! -f ${wheels[0]} ]]; then
      echo "deploy: expected one cayiforge wheel, got: ${wheels[*]}" >&2
      exit 1
    fi
    wheel=${wheels[0]##*/}
    version=${wheel#cayiforge-}
    version=${version%%-*}
    cp "${wheels[0]}" "$build/"
    uv run --frozen --quiet python -I "$work/src/scripts/alarms_requirements.py" \
      "$work/export.txt" "$build" --cayiforge "$version"
    # El binario sale del árbol de ese commit, en el sandbox de Nix (README de cayi-notify).
    out=$(nix build --no-link --print-out-paths "path:$work/src#cayi-notify")
    install -m 0755 "$out/bin/cayi-notify" "$build/cayi-notify"
    (cd "$build" && sha256sum "$wheel" > cayiforge.sha256 && sha256sum cayi-notify > cayi-notify.sha256)
    echo "deploy: $(sed 's/  / /' "$build/cayiforge.sha256")"
    echo "deploy: $(sed 's/  / /' "$build/cayi-notify.sha256")"
    echo "deploy: $(grep -c '==' "$build/manifest.txt") distributions in manifest.txt"
    git ls-tree -r -z --name-only "$commit" -- server/cayi-alarms server/cayi-notify/scripts \
      configs/alarms | (cd "$work/src" && xargs -0 cp --parents -t "$work/send")
    echo "deploy: active alarms in origin/main:"
    grep -E '^[[:space:]]*config[[:space:]]*=' "$work/src/configs/alarms/live.toml" \
      || echo "  (none)"
    confirm "install it on $host?"
    tar -c --owner=root:0 --group=root:0 -f - -C "$work/send" . \
      | project_ssh "$host" "$remote_unpack bash \"\$d/x/server/cayi-alarms/install.sh\" $commit \"\$d/x\""
    ;;

  configs)
    commit=$(main_commit)
    echo "deploy: configs from origin/main = $(git log -1 --format='%H %s (%cr)' "$commit")"
    echo "deploy: active alarms in it:"
    git show "$commit:configs/alarms/live.toml" | grep -E '^[[:space:]]*config[[:space:]]*=' \
      || echo "  (none)"
    confirm "put them on $host (and run a test cycle)?"
    git archive --format=tar "$commit" configs/alarms \
      | project_ssh "$host" "$remote_unpack bash $admin configs $commit \"\$d/x\""
    ;;

  rearm)
    name=${2:-}
    if [[ ! $name =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]]; then
      echo "deploy: rearm needs the name of an alarm (its config's name)" >&2
      exit 2
    fi
    project_ssh "$host" "bash $admin rearm $name" < /dev/null
    ;;

  routes)
    # Datos privados: nunca van al repo, ni a un argumento. El correo va encendido, pero sin cuenta
    # (email-credentials) no hace nada.
    read -r -p "deploy: Cayi's Telegram user_id (a number): " user_id
    read -r -p "deploy: the id of the alarms chat (a group: negative, -100... if supergroup): " chat_id
    if [[ ! $user_id =~ ^[1-9][0-9]{0,15}$ || ! $chat_id =~ ^-[1-9][0-9]{0,19}$ ]]; then
      echo "deploy: user_id must be a positive number and the chat id a negative one" >&2
      exit 2
    fi
    json=$(printf '{"v":1,"spool":"/var/lib/cayi-alarms","telegram":{"script":"%s","user_id":%s,"chats":{"alarms":%s}},"healthcheck":"%s","email":"%s","routes":{"alarms":{"urgent":"alarms","quiet":"alarms","email":true}}}' \
      /opt/cayi-alarms/current/notify/telegram.sh "$user_id" "$chat_id" \
      /opt/cayi-alarms/current/notify/healthcheck.sh /opt/cayi-alarms/current/notify/email.sh)
    confirm "write routes.json on $host and (re)start cayi-notify?"
    printf '%s\n' "$json" | project_ssh "$host" "bash $admin routes"
    ;;

  telegram-token)
    read -r -s -p "deploy: paste the bot token from BotFather (it is not shown): " token
    echo
    if [[ ! $token =~ ^[0-9]{1,20}:[A-Za-z0-9_-]{20,100}$ ]]; then
      echo "deploy: that does not look like a bot token; nothing changed" >&2
      exit 2
    fi
    confirm "write it on $host and (re)start cayi-notify?"
    printf '%s\n' "$token" | project_ssh "$host" "bash $admin telegram-token"
    ;;

  healthcheck)
    case ${2:-} in
      alarms | notify) which=$2 ;;
      *)
        echo "$usage" >&2
        exit 2
        ;;
    esac
    read -r -s -p "deploy: paste the ping URL of the $which check (it is not shown): " url
    echo
    if [[ ! $url =~ ^https://hc-ping\.com/[A-Za-z0-9_-]+(/[a-z0-9_-]+)?$ ]]; then
      echo "deploy: that is not an https://hc-ping.com/... URL; nothing changed" >&2
      exit 2
    fi
    confirm "write it on $host?"
    printf '%s\n' "$url" | project_ssh "$host" "bash $admin healthcheck $which"
    ;;

  email-credentials)
    # La cuenta que manda, y a dónde. Lo comprueba el servidor (email.sh format); aquí, lo justo para
    # no gastar un toque en una errata.
    echo "deploy: the account that SENDS the alerts (a new one, only for this), and where they go."
    read -r -p "deploy: SMTP server [smtp.gmail.com:465]: " server
    server=${server:-smtp.gmail.com:465}
    read -r -p "deploy: its user (for Gmail, the whole address): " user
    read -r -s -p "deploy: its app password (it is not shown): " password
    echo
    read -r -p "deploy: from which address [$user]: " from
    from=${from:-$user}
    read -r -p "deploy: to which address: " to
    # Google enseña la contraseña de aplicación en cuatro grupos de cuatro letras, y al copiarla
    # vienen los espacios (a veces, de los que no se parten); no son parte de ella.
    password=${password//$'\xc2\xa0'/ }
    if [[ $password =~ ^([a-z]{4})\ ([a-z]{4})\ ([a-z]{4})\ ([a-z]{4})$ ]]; then
      password=${password// /}
    fi
    address='^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$'
    if [[ ! $server =~ ^[A-Za-z0-9.-]+:[0-9]{1,5}$ || -z $user || -z $password \
      || ! $from =~ $address || ! $to =~ $address ]]; then
      echo "deploy: the server is host:port, from and to are one address each, and the user and the" \
        "password cannot be empty; nothing changed" >&2
      exit 2
    fi
    if [[ $server == smtp.gmail.com:* && ! $password =~ ^[a-z]{16}$ ]]; then
      echo "deploy: a Gmail app password is 16 letters, and that is something else (its usual" \
        "password does not work here); nothing changed" >&2
      exit 2
    fi
    confirm "write it on $host and (re)start cayi-notify?"
    printf '%s\n' "server=$server" "user=$user" "password=$password" "from=$from" "to=$to" \
      | project_ssh "$host" "bash $admin email-credentials"
    ;;

  email-off)
    confirm "stop the alerts by email on $host (Telegram stays) and delete its password there?"
    project_ssh "$host" "bash $admin email-off" < /dev/null
    ;;

  status)
    case ${2:-} in
      "") enter=$(ops_host) ;;
      --root) enter=$host ;;
      *)
        echo "$usage" >&2
        exit 2
        ;;
    esac
    project_ssh "$enter" "bash $admin status" < /dev/null
    ;;

  check)
    # Copias de cada unidad que prueban qué les deja hacer su jaula (server/cayi-alarms/jails.sh).
    project_ssh "$host" "bash $admin check" < /dev/null
    ;;

  test)
    # Un sobre de prueba que el repartidor lleva al chat; dice qué mirar después (admin.sh).
    project_ssh "$host" "bash $admin test" < /dev/null
    ;;

  pull-state)
    # Solo lectura en el servidor, como ops, y solo lo del vivo: ops no puede leer state/ (del
    # repartidor) ni las credenciales de /etc, aunque se pidieran.
    dir=${2:-}
    dir=${dir%/}
    if [[ -z $dir ]]; then
      echo "$usage" >&2
      exit 2
    fi
    if [[ -e $dir && (! -d $dir || -n $(ls -A -- "$dir")) ]]; then
      echo "deploy: $dir is not an empty folder: pull into a new one" >&2
      exit 2
    fi
    if [[ -e $dir.tar || -L $dir.tar ]]; then
      echo "deploy: $dir.tar is already there: pull into another folder" >&2
      exit 2
    fi
    enter=$(ops_host)
    remote='set -eu; if [ "$(id -u)" = 0 ]; then echo "deploy: enter as ops, not as root" >&2;'
    remote+=' exit 2; fi; cd /var/lib/cayi-alarms; set --;'
    remote+=' for p in seen outbox/alarms live/cursor live/since live/engines live/active; do'
    remote+=' if [ -e "$p" ]; then set -- "$@" "$p"; fi; done;'
    # ustar: sin cabeceras extendidas, que pulled.py no admite (todos los nombres caben).
    # tar sale con 1 si un archivo cambia mientras lo lee (el vivo escribe cada minuto): lo
    # copiado está entero; se dice, y parity dirá si falta algo. Otro código, sí es un fallo.
    remote+=' s=0; tar -c --format=ustar -f - --exclude=seen/.fetch -- "$@" || s=$?;'
    remote+=' if [ "$s" -eq 1 ]; then echo "deploy: tar says some files changed while it read'
    remote+=' them (the live writes every minute): the copy is whole; if parity misses something,'
    remote+=' pull again" >&2; elif [ "$s" -ne 0 ]; then exit "$s"; fi'
    # Lo que llega puede venir de un atacante: no se extrae. Se guarda entero, con tope y en solo
    # lectura, y lo comprueba y escribe cayiforge.alarms.pulled. El tope, su MAX_TAR_BYTES; se corta
    # un byte después, para que él vea que se pasó.
    max_tar_bytes=1000000000
    mkdir -p -- "$(dirname -- "$dir")"
    tar=$(mktemp -- "$dir.XXXXXX.part")
    trap 'rm -f -- "${tar:?}"' EXIT
    set +o pipefail
    project_ssh_raw "$enter" "$remote" < /dev/null | head -c $((max_tar_bytes + 1)) > "$tar"
    pulled=${PIPESTATUS[0]}
    set -o pipefail
    if ((pulled != 0 && $(stat -c %s -- "$tar") <= max_tar_bytes)); then
      echo "deploy: could not pull the state (exit $pulled); nothing kept. If ops cannot enter the" \
        "folder, it is not in the group cayi-alarms yet (install puts it there)" >&2
      exit 1
    fi
    chmod 0400 -- "$tar"
    ln -- "$tar" "$dir.tar" # falla si ya está; el temporal lo borra la trampa
    echo "deploy: what the server sent is in $dir.tar, whole and read-only"
    uv run --frozen --quiet python -P -m cayiforge.alarms.pulled "$dir.tar" "$dir"
    echo "deploy: the live state is in $dir ($(du -sh -- "$dir" | cut -f 1)). Compare it with:"
    echo "  uv run python -m cayiforge.alarms parity --state $dir --start … --end … --text"
    ;;

  uninstall)
    case ${2:-} in
      "") args="" ;;
      --purge) args=--purge ;;
      *)
        echo "$usage" >&2
        exit 2
        ;;
    esac
    commit=$(main_commit)
    echo "deploy: uninstall.sh from origin/main = $(git log -1 --format='%H %s (%cr)' "$commit")"
    if [[ -n $args ]]; then
      # Se lleva lo que vio el vivo (la base de parity), la bandeja y el token: sin copia.
      echo "deploy: --purge also deletes /var/lib/cayi-alarms (what the live saw and the outbox)" \
        "and /etc/cayi-alarms and /etc/cayi-notify (the bot token, the mail account and the check URLs)."
      read -r -p "Type PURGE to delete them on $host: " answer || answer=
      [[ $answer == PURGE ]] || { echo "deploy: nothing purged"; exit 1; }
    else
      confirm "uninstall the alarms from $host (keeping their data)?"
    fi
    git archive --format=tar "$commit" server/cayi-alarms/uninstall.sh \
      server/cayi-alarms/checks.sh \
      | project_ssh "$host" "$remote_unpack bash \"\$d/x/server/cayi-alarms/uninstall.sh\" $args"
    ;;

  *)
    echo "$usage" >&2
    exit 2
    ;;
esac
