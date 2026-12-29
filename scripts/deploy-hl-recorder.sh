#!/usr/bin/env bash
# Instala, actualiza o desinstala el grabador de Hyperliquid en el servidor, siempre con el código
# de origin/main (lo ya revisado y subido), en una sola conexión ssh como root: un toque de
# llave USB. Antes, `git fetch` (docs/servidor.md).
#
#   scripts/deploy-hl-recorder.sh install
#   scripts/deploy-hl-recorder.sh uninstall [--purge [--lose-unpulled-marks]]
#   scripts/deploy-hl-recorder.sh healthcheck       # pone la URL del check de las velas
#   scripts/deploy-hl-recorder.sh healthcheck mark  # y la del check del mark, otro distinto
#
# Manda por ssh un `git archive` de server/hl-recorder y, en el servidor, lo extrae en un
# directorio temporal y ejecuta su install.sh o uninstall.sh. El host es south-cayi-root, o
# $HL_RECORDER_ROOT_HOST, de ssh/config (el del repo: scripts/project-ssh.sh). La primera instalación (sin nada grabado en el servidor) se niega, y sale
# con 3, si el RECORDING_SINCE de origin/main es anterior a ayer (docs/servidor.md). Con --purge,
# el tar lleva además el sha256 de cada hora del mark que tiene el PC, y uninstall.sh no borra
# nada si el servidor tiene alguna que no esté (salvo con --lose-unpulled-marks).
set -euo pipefail

host=${HL_RECORDER_ROOT_HOST:-south-cayi-root}
# shellcheck source=scripts/project-ssh.sh
source "$(dirname "$0")/project-ssh.sh"

# La URL del check es un secreto ligero (quien la tenga puede avisar en nombre del grabador): se
# pide sin eco y viaja por la entrada de ssh, nunca en un comando, así que no queda en ningún
# historial ni en /proc. En el servidor, root:root 0600: la lee systemd, como root.
if [[ ${1:-} == healthcheck ]]; then
  case ${2:-} in
    "")
      what=candles env=healthcheck.env var=HL_RECORDER_HEALTHCHECK_URL
      test_it='systemctl start hl-recorder.service && echo "recorded: the check should be up now"'
      unit=hl-recorder.service
      ;;
    mark)
      what=mark env=mark-healthcheck.env var=HL_MARK_RECORDER_HEALTHCHECK_URL
      # Lee la URL al arrancar: se reinicia, y avisa al acabar la hora.
      test_it='systemctl restart hl-mark-recorder.service && echo "restarted: it pings at the end'
      test_it+=' of each hour with at least 90 % coverage"'
      unit=hl-mark-recorder.service
      ;;
    *)
      echo "deploy: unknown option ${2} (only mark)" >&2
      exit 2
      ;;
  esac
  project_ssh_ready "$host" || exit 1
  read -r -s -p "deploy: paste the ping URL of the $what check (it is not shown): " url
  echo
  url_shape='^https://hc-ping\.com/[A-Za-z0-9_-]+(/[a-z0-9_-]+)?$'
  if [[ ! $url =~ $url_shape ]]; then
    echo "deploy: that is not an https://hc-ping.com/... URL; nothing changed" >&2
    exit 2
  fi
  read -r -p "deploy: write it on $host and test the $what recorder with it? [y/N] " answer
  [[ $answer == y ]] || { echo "deploy: cancelled"; exit 1; }
  remote='set -eu; umask 077; install -d -m 0700 /etc/hl-recorder; '
  remote+="cat > /etc/hl-recorder/.$env.new; "
  remote+="mv -f /etc/hl-recorder/.$env.new /etc/hl-recorder/$env; "
  remote+="ls -l /etc/hl-recorder/$env; "
  remote+="if systemctl cat $unit > /dev/null 2>&1; then $test_it; "
  remote+='else echo "not installed yet: it will ping once installed"; fi'
  printf '%s=%s\n' "$var" "$url" | project_ssh "$host" "$remote"
  exit
fi
send_pc_marks=0
case ${1:-} in
  install) script=install.sh ;;
  uninstall)
    script=uninstall.sh
    case ${2:-} in
      "") args="" ;;
      --purge)
        case ${3:-} in
          "")
            args="--purge --pc-marks \"\$d/pc-marks.sha256\""
            send_pc_marks=1
            ;;
          --lose-unpulled-marks) args="--purge --lose-unpulled-marks" ;;
          *)
            echo "deploy: unknown option ${3}" >&2
            exit 2
            ;;
        esac
        ;;
      *)
        echo "deploy: unknown option ${2}" >&2
        exit 2
        ;;
    esac
    ;;
  *)
    echo "usage: $0 install | uninstall [--purge [--lose-unpulled-marks]] | healthcheck [mark]" >&2
    exit 2
    ;;
esac

project_ssh_ready "$host" || exit 1
cd "$(dirname "$0")/.."
commit=$(git rev-parse --verify 'origin/main^{commit}')
# El hash va dentro del comando que interpreta el shell remoto: solo puede ser hexadecimal.
if [[ ! $commit =~ ^[0-9a-f]{40}$ ]]; then
  echo "deploy: unexpected commit id $commit" >&2
  exit 1
fi
echo "deploy: $script from origin/main = $(git log -1 --format='%H %s (%cr)' "$commit")"
git ls-tree --name-only "$commit" server/hl-recorder/ | grep -q install.sh \
  || { echo "deploy: origin/main has no server/hl-recorder" >&2; exit 1; }
first_check=
if [[ $script == install.sh ]]; then
  # `$d` lo expande el shell remoto: es el temporal donde extrae el código (abajo).
  args="$commit \"\$d/server/hl-recorder\""
  # El suelo de lo grabado en el PC: ninguna grabación honrada es anterior a la instalación, y
  # uno viejo deja que un servidor comprometido rellene con velas falsas lo que ya no está en la
  # ventana de la API. Si es la primera, tiene que llevar su día (o el anterior, por la hora UTC).
  since=$(git show "$commit:src/cayiforge/data/recorded.py" \
    | sed -n 's/^RECORDING_SINCE = pd.Timestamp("\([0-9-]*\)".*/\1/p')
  if [[ ! $since =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
    echo "deploy: cannot read RECORDING_SINCE in origin/main's recorded.py" >&2
    exit 1
  fi
  yesterday=$(date -u -d '1 day ago' +%F)
  echo "deploy: RECORDING_SINCE in origin/main is $since (UTC)"
  if [[ $since < $yesterday ]]; then
    refusal="deploy: first install, but RECORDING_SINCE in origin/main is $since, before"
    refusal+=" $yesterday: set it to today (UTC) in src/cayiforge/data/recorded.py, get it into"
    refusal+=" origin/main and deploy again (docs/servidor.md). Nothing changed."
    # Primera vez: ningún archivo grabado (una primera instalación fallida deja los directorios).
    first_check='if [ -z "$(find /var/lib/hl-recorder/candles -name '\''*.json.gz'\'' -print -quit'
    first_check+=" 2>/dev/null)\" ]; then echo '$refusal' >&2; exit 3; fi; "
  fi
fi
add_files=()
if ((send_pc_marks)); then
  # Las horas del mark que tiene el PC, también las apartadas por una revocación, como las da
  # sha256sum y con la ruta que tienen en el servidor. Viajan en el tar, como pc-marks.sha256.
  listing=$(mktemp -d)
  trap 'rm -rf "$listing"' EXIT
  for dir in data/raw/hyperliquid/marks data/raw/hyperliquid/revoked/marks; do
    if [[ -d $dir ]]; then
      (cd "$dir" && find . -maxdepth 1 -type f -name '*.jsonl.gz' -printf '%f\0' \
        | xargs -0 -r sha256sum --)
    fi
  done | sed 's|  |  marks/|' > "$listing/pc-marks.sha256"
  echo "deploy: the PC has $(wc -l < "$listing/pc-marks.sha256") mark files; the purge stops" \
    "if the server has any other"
  add_files=(--add-file="$listing/pc-marks.sha256")
fi
if [[ $args == --purge* ]]; then
  # Regla de Cayi (2026-11-17, Rv3a): tras el purge, la copia del PC es la única del mark. Y,
  # no basta una `y` (Pur-a): hay que escribir PURGE, como
  # UNBLOCK y REVOKE en record-hyperliquid.sh. Sin terminal (o con la entrada cerrada), nada.
  echo "deploy: --purge deletes the server's copy for good. Do not run it until" \
    "data/raw/hyperliquid (marks included) is in the backup of this PC" \
    "(docs/servidor.md, \"Desinstalar\")."
  read -r -p "Type PURGE to delete what $host recorded: " answer || answer=
  [[ $answer == PURGE ]] || { echo "deploy: nothing purged"; exit 1; }
else
  read -r -p "deploy: run it on $host? [y/N] " answer
  [[ $answer == y ]] || { echo "deploy: cancelled"; exit 1; }
fi

# En el servidor: extraer en un temporal de root, ejecutar y borrar el temporal pase lo que pase.
remote="set -eu; $first_check"
remote+='d=$(mktemp -d); trap '\''rm -rf "$d"'\'' EXIT; tar -x -f - -C "$d"; '
remote+="bash \"\$d/server/hl-recorder/$script\" $args"
git archive --format=tar "${add_files[@]}" "$commit" server/hl-recorder | project_ssh "$host" "$remote"
