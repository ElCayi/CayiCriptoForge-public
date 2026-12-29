# shellcheck shell=bash
# Entrar en los servidores del proyecto con el ssh/config y el ssh/known_hosts del repo, y no con
# los de quien lo lanza: así vale igual en el sandbox, donde no hay ~/.ssh, y ningún servidor entra
# sin su huella fijada. Se carga con `source` (los deploy-*.sh y record-hyperliquid.sh).

project_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)

# Dice si `alias` tiene su IP en ssh/config y su huella en ssh/known_hosts. Si falta algo, dice qué
# y sale con 1, sin conectar a nada.
project_ssh_ready() { # alias
  local alias=$1 found address='' key='' missing=()
  # Lo que valen HostName y HostKeyAlias para ese alias: el primero de cada uno, como en ssh.
  found=$(awk -v want="$alias" '
    $1 == "Host" { on = 0; for (i = 2; i <= NF; i++) if ($i == want) on = 1 }
    on && $1 == "HostName" && address == "" { address = $2 }
    on && $1 == "HostKeyAlias" && key == "" { key = $2 }
    END { print address "|" key }' "$project_root/ssh/config")
  IFS='|' read -r address key <<< "$found"
  if [[ -z $address || -z $key ]]; then
    echo "deploy: '$alias' is not one of the servers in ssh/config" >&2
    return 1
  fi
  if [[ ! $address =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ && ! $address =~ ^[0-9a-fA-F]*:[0-9a-fA-F:]+$ ]]; then
    missing+=("its IP in ssh/config (HostName is still $address)")
  fi
  if ! awk -v want="$key" '$1 == want && $2 == "ssh-ed25519" && $3 ~ /^AAAA[A-Za-z0-9+\/=]+$/ { ok = 1 }
    END { exit !ok }' "$project_root/ssh/known_hosts"; then
    missing+=("its host key in ssh/known_hosts (a line '$key ssh-ed25519 AAAA…')")
  fi
  if ((${#missing[@]})); then
    echo "deploy: not connecting to $alias. Missing:" >&2
    printf '  - %s\n' "${missing[@]}" >&2
    echo "Both come from the provider's panel and Cayi checks them (docs/servidor.md, \"Entrar" \
      "por ssh\"). Nothing changed" >&2
    return 1
  fi
}

# Lo que llega del servidor va a la terminal de quien lo lanza, y un servidor comprometido (o un
# servicio, por su journal) podría mandar secuencias de control: borrar un FAIL, pintar un "ok:",
# escribir en el portapapeles. Cada carácter que no se imprime, menos el salto de línea y el
# tabulador, sale como `?`. Se hace aquí porque un servidor así se salta lo suyo. Python, y no sed:
# sed guarda la línea entera, que podría no acabar nunca, y depende del idioma de la terminal.
clean_terminal='
import codecs, os, signal, sys
signal.signal(signal.SIGINT, signal.SIG_DFL)
decoder = codecs.getincrementaldecoder("utf-8")("replace")
while True:
    chunk = os.read(0, 65536)
    text = decoder.decode(chunk, final=not chunk)  # al acabar, lo que quedara de un carácter cortado
    clean = "".join(c if c.isprintable() or c in "\n\t" else "?" for c in text)
    sys.stdout.buffer.write(clean.encode())
    sys.stdout.buffer.flush()
    if not chunk:
        break
'

# Corre una orden con su salida tal cual y sus errores limpios; sale con el código de la orden.
clean_errors() { # orden y sus argumentos
  (
    set +e
    {
      "$@" 2>&1 >&3 3>&- | python3 -I -c "$clean_terminal" >&2 3>&-
      exit "${PIPESTATUS[0]}"
    } 3>&1
  )
}

# Una conexión: `project_ssh <alias> <orden>`; sale con el código de ssh. Desde la raíz, porque
# ssh/config nombra su known_hosts con una ruta relativa.
project_ssh() {
  (
    set +e
    project_ssh_raw "$@" | python3 -I -c "$clean_terminal"
    exit "${PIPESTATUS[0]}"
  )
}
# El usuario con el que entra `alias`: el primero de ssh/config, como en ssh.
project_ssh_user() { # alias
  awk -v want="$1" '
    $1 == "Host" { on = 0; for (i = 2; i <= NF; i++) if ($i == want) on = 1 }
    on && $1 == "User" { print $2; exit }' "$project_root/ssh/config"
}
# Lo mismo con la salida tal cual, para lo que no va a la terminal (un tar); los errores, limpios.
project_ssh_raw() {
  project_ssh_ready "$1" || return
  command -v python3 > /dev/null || {
    echo "deploy: python3 is missing: it cleans what the server writes to this terminal" >&2
    return 1
  }
  # Lo dice este script porque ssh puede callárselo: su aviso de tocar la llave solo sale si escribe en
  # una terminal, y aquí escribe en el filtro.
  local user
  user=$(project_ssh_user "$1")
  echo "deploy: connecting to $1${user:+ as $user}: touch the key when it blinks" >&2
  (
    cd "$project_root" || exit 1
    clean_errors ssh -F ssh/config "$@"
  )
}

# El principio de una orden remota que recibe un tar: extraerlo en un temporal de root, seguir con la
# orden y borrar el temporal pase lo que pase. Root corre lo de dentro, así que nada de lo que traiga
# el tar decide de quién es: con los dueños del tar, el uid de quien lo hizo (1000, que allí es ops)
# se quedaría con los scripts y, por la entrada `./`, con el propio temporal. Por eso va también en
# una subcarpeta: $d sigue 0700 y de root. Lo usan deploy-alarms.sh y deploy-host.sh.
# shellcheck disable=SC2016
remote_unpack='set -eu; d=$(mktemp -d); trap '\''rm -rf "$d"'\'' EXIT; mkdir "$d/x";'
# shellcheck disable=SC2016
remote_unpack+=' tar -x --no-same-owner --no-same-permissions -f - -C "$d/x"; '
