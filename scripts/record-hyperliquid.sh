#!/usr/bin/env bash
# Graba en el catálogo lo que sirve hoy la API de Hyperliquid (las 5000 últimas velas de cada
# intervalo, en 1m unos 3,5 días, y el funding) antes de que salga de su ventana. Con --pull, antes
# trae lo que ha grabado el servidor (docs/datos.md, "Grabación de Hyperliquid"), velas y horas
# selladas del mark: una conexión ssh como ops a south-cayi, o a $HL_RECORDER_HOST, y un toque de
# llave USB. Necesita uv y git en el PATH (y ssh y python3 con --pull): el dev shell, o sin terminal
# `direnv exec <checkout>` o `nix develop <checkout> -c`. Si flake.nix o flake.lock cambiaron y
# nadie los volvió a autorizar, direnv no carga el dev shell (`direnv exec` ejecuta igual):
# entonces sale con 1 y pide `direnv allow`.
#
#   scripts/record-hyperliquid.sh [--pull | --unblock [--ignore ARCHIVO]... | --revoke-since FECHA]
#     [--server south|north] [checkout]
#
# El checkout, por defecto, el de este script. Con --server north, las tres opciones van con lo que
# graba north y con su archivo, data/raw/hyperliquid/north; sin él, con lo de SOUTH. En los dos se entra
# con el ssh/config y la huella de este repo (project-ssh.sh): en el sandbox no hay ~/.ssh. Solo si está
# $HL_RECORDER_HOST se entra en SOUTH por ese host, con el ~/.ssh de quien lo lanza.
#
# Sale con 3, sin grabar, si el checkout no es el principal en main o si lo que decide qué escribe
# la ingesta tiene cambios sin commitear: escribiría con código sin revisar en el único catálogo,
# cuya historia de Hyperliquid no se puede volver a pedir. Con 2 si no pudo traer lo del servidor,
# con 4 si lo grabó todo pero el servidor lleva más de 12 h (north, 1 h) sin grabar algún intervalo,
# con 5 si lo traído llegó incompleto (inocente: se reintenta), con 6 si es un incidente: lo traído
# no es lo que manda un grabador honrado, o lo grabado ya estaba bloqueado por otro
# (docs/servidor.md, "Modelo de amenaza"), y con 7 si lo grabó todo pero ops no pudo leer marks/ en
# el servidor (las velas sí llegan; el mark, no). Con 9, solo con --server north, si una copia de este
# PC ya no es la que se trajo: no importa nada ni bloquea. --unblock lo desbloquea a mano, con confirmación;
# con --ignore, antes ignora ese archivo grabado (candles/<intervalo>/<fin>.json.gz) de un tramo que
# no cuadró en el último incidente, por si fue Hyperliquid quien corrigió una vela. --revoke-since
# quita del catálogo lo que rellenaron los pulls desde FECHA (UTC) y aparta sus archivos, con
# confirmación.
set -euo pipefail

# Lo que decide qué escribe la ingesta: su código (tests/test_record.py comprueba que cubre todo
# lo que importa), sus dependencias, su entorno, este script, el que manda a north y cómo se entra.
guarded=(
  src/cayiforge/__init__.py src/cayiforge/data pyproject.toml uv.lock flake.nix flake.lock
  scripts/record-hyperliquid.sh scripts/hl-send.sh scripts/project-ssh.sh ssh
)

refuse() {
  echo "record-hyperliquid: not recording: $1" >&2
  exit 3
}

# El require_allowed del .envrc deja esta variable cuando corta la carga del dev shell.
if [[ -n ${DIRENV_REQUIRED:-} ]]; then
  echo "record-hyperliquid: run direnv allow; these changed since it was last allowed:" \
    "$DIRENV_REQUIRED" >&2
  exit 1
fi

pull=0 unblock=0 revoke_since='' ignore=() marks_unread=0 server=south
case ${1:-} in
  --pull) pull=1 && shift ;;
  --unblock)
    unblock=1 && shift
    while [[ ${1:-} == --ignore ]]; do
      ignore+=(--ignore "${2:?--ignore needs a file, e.g. candles/1m/20261120T081700Z.json.gz}")
      shift 2
    done
    # Lo que queda es el checkout: un archivo grabado ahí es un --ignore olvidado.
    if [[ ${1:-} == *.json.gz ]]; then
      echo "record-hyperliquid: each file needs its own --ignore: --ignore $1" >&2
      exit 1
    fi
    ;;
  --revoke-since)
    revoke_since=${2:?--revoke-since needs a date, e.g. 2026-11-20 or 2026-11-20T08:00}
    shift 2
    ;;
esac
if [[ ${1:-} == --server ]]; then
  if ! ((pull || unblock)) && [[ -z $revoke_since ]]; then
    echo "record-hyperliquid: --server goes after --pull, --unblock or --revoke-since" >&2
    exit 1
  fi
  server=${2:?--server needs a name: south or north}
  shift 2
fi
# Lo que queda es el checkout, y nada más: una opción detrás de él se perdería, y la orden iría a otro
# servidor.
if (($# > 1)) || [[ ${1:-} == -* ]]; then
  echo "record-hyperliquid: unexpected arguments: $* (options go in the order of the usage at the" \
    "top of this script, and the checkout, last)" >&2
  exit 1
fi
# Los servidores: el alias de ssh de ops y su archivo en el PC (el mismo que en
# src/cayiforge/data/servers.py). $HL_RECORDER_HOST cambia solo el de SOUTH.
case $server in
  south) host=south-cayi archive=data/raw/hyperliquid flag='' ;;
  north) host=north archive=data/raw/hyperliquid/north flag=' --server north' ;;
  *)
    echo "record-hyperliquid: no server is called $server: south or north" >&2
    exit 1
    ;;
esac
repo_ssh=1
if [[ $server == south && -n ${HL_RECORDER_HOST:-} ]]; then
  host=$HL_RECORDER_HOST repo_ssh=0
elif ((pull)) && [[ -n ${HL_RECORDER_HOST:-} ]]; then
  # Puesta para SOUTH, metería lo suyo en el archivo de north.
  echo "record-hyperliquid: NOTE: ignoring HL_RECORDER_HOST=$HL_RECORDER_HOST, which is only for" \
    "south; connecting to $host" >&2
fi
# Lo más que puede ocupar lo traído, como MAX_TAR_BYTES en src/cayiforge/data/recorded.py: un
# servidor comprometido no puede llenar el disco del PC. Se corta en un byte más, y la ingesta,
# al ver que pasa del tope, lo trata como incidente.
max_tar_bytes=1000000000
# Del mark (unos 430 MB al año), el servidor manda solo las horas que el PC no tiene, y como mucho
# esto por pull, las más viejas primero: así el primero tras instalarlo, o tras perder las del PC,
# no pasa del tope de arriba aunque el servidor lleve años grabando. Lo que no cabe, al siguiente.
max_mark_bytes=500000000

tools=(uv git)
if ((pull)); then tools+=(ssh flock python3); fi
for tool in "${tools[@]}"; do
  if ! command -v "$tool" > /dev/null; then
    echo "record-hyperliquid: $tool is missing (run it with direnv exec or nix develop -c)" >&2
    exit 1
  fi
done

here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=scripts/project-ssh.sh
source "$here/project-ssh.sh"
cd "${1:-$here/..}"
repo=$(pwd -P)
# En un worktree, data/ es un symlink al catálogo del principal (la ingesta también lo rechaza).
git_dir=$(git rev-parse --absolute-git-dir)
if [[ $git_dir != $(git rev-parse --path-format=absolute --git-common-dir) ]]; then
  refuse "$repo is a worktree; record from the main checkout"
fi
branch=$(git symbolic-ref --quiet --short HEAD || echo "a detached HEAD")
if [[ $branch != main ]]; then
  refuse "$repo is on $branch, not on main"
fi
dirty=$(git status --porcelain --untracked-files=all -- "${guarded[@]}")
if [[ -n $dirty ]]; then
  refuse "uncommitted changes in what the ingest runs, in $repo:"$'\n'"$dirty"
fi

ingest=(--source hyperliquid)
if ((unblock)); then
  ingest=(--unblock "${ignore[@]}")
elif [[ -n $revoke_since ]]; then
  ingest=(--revoke-since "$revoke_since")
fi
if [[ $server != south ]]; then ingest+=(--server "$server"); fi
if ((pull)) && [[ -e $archive/BLOCKED ]]; then
  echo "record-hyperliquid: BLOCKED after an incident, not connecting:" >&2
  cat "$archive/BLOCKED" >&2
  echo "Check the server, then scripts/record-hyperliquid.sh --unblock$flag" >&2
  exit 6
fi
# Sin su IP o su huella en el repo, no se conecta.
if ((pull && repo_ssh)) && ! project_ssh_ready "$host"; then exit 2; fi
# La conexión: el tar sale tal cual y lo que el servidor escriba en stderr, limpio: va a la terminal.
connect() { # orden remota
  if ((repo_ssh)); then
    project_ssh_raw "$host" "$1"
    return
  fi
  # Lo dice este script porque ssh, escribiendo en el filtro, se calla su aviso (project-ssh.sh).
  echo "record-hyperliquid: connecting to $host: touch the key when it blinks" >&2
  clean_errors ssh "$host" "$1"
}
# Las horas del mark que ya tiene el PC, también las apartadas por una revocación (que así no
# vuelven), con la ruta que tienen en el servidor: `marks/<nombre>`, una por línea.
pc_marks() {
  local dir
  for dir in "$archive/marks" "$archive/revoked/marks"; do
    if [[ -d $dir ]]; then
      find "$dir" -maxdepth 1 -type f -name '*.jsonl.gz' -printf 'marks/%f\n'
    fi
  done
}
# Lo que ya tiene el PC, uno por línea. De north, todo, no solo el mark; los temporales de un corte
# acaban en .tmp y no cuentan.
pc_has() {
  local root dir
  if [[ $server == south ]]; then
    pc_marks
    return
  fi
  for root in "$archive" "$archive/revoked"; do
    for dir in candles funding meta fees marks; do
      if [[ -d $root/$dir ]]; then find "$root/$dir" -type f -name '*.gz' -printf "$dir/%P\n"; fi
    done
  done
}
# Antes del ssh y su toque de llave USB: con el catálogo reservado (otra ingesta escribiéndolo, o un
# incubate o una banda leyéndolo), la ingesta se negaría después de traerlo (revisor del corrector
# del paso 4, m-8). Sin esperar; luego la ingesta lo reserva ella.
if ((pull)) && [[ -d data/catalog ]] && ! flock -n data/catalog/.lock true; then
  echo "record-hyperliquid: the catalog is in use (an ingest writing it, or an incubate or a" \
    "band reading it): not connecting; run it again when it ends" >&2
  exit 1
fi
if ((pull)); then
  tar=$(mktemp --suffix=.tar)
  trap 'rm -f "$tar"' EXIT
  # Una sola conexión: todas las velas grabadas (unos MB al año) y las horas del mark que el PC no
  # tiene (pc_marks, por la entrada de ssh), en un tar. Nunca marks-tmp/, la hora en curso. Sin
  # marks/ (el grabador del mark sin instalar), solo las velas. Con marks/, el tar lleva su
  # directorio, aunque no haya horas nuevas: así la ingesta sabe que lo miró. Si ops no puede
  # listarlo, manda las velas y sale con 7 (con más de 1, tar no pudo). Lo que no cabe en
  # $max_mark_bytes lo dice el servidor por stderr, y también si no manda ninguna teniendo más que
  # el PC (un awk o un sort que fallan, que sin pipefail no se notarían). La ingesta lo guarda como
  # evidencia, lo comprueba antes de copiar nada y no sobrescribe lo que ya tiene.
  #
  # Solo viajan nombres de horas selladas: find solo lista los que lo son entero (un nombre
  # plantado con saltos de línea podría formar una línea válida, que tumbaría el pull o traería una
  # hora dos veces), y otro find avisa por stderr de lo demás. Segunda barrera: a tar solo le llega
  # una línea si es entera `marks/<nombre de una hora sellada> <tamaño>`, y la lee con
  # --verbatim-files-from, así que nada puede colar una opción como -T, que metería en el tar
  # archivos de fuera de marks/. Sin llaves en las expresiones: los mawk de Debian anteriores a
  # 2020 no las entienden.
  digit='[0-9]'
  stamp="$digit$digit$digit$digit$digit$digit$digit${digit}T$digit$digit$digit$digit$digit$digit"
  stamp+="\\.$digit$digit${digit}Z"
  mark_name="marks/${stamp}_$stamp(-[2-9]|-[1-9][0-9]+)?\\.jsonl\\.gz"
  mark_line="^marks\\/${stamp}_$stamp(-[2-9]|-[1-9][0-9]+)?\\.jsonl\\.gz [0-9]+\$"
  remote="cd /var/lib/hl-recorder || exit 2; have=\$(cat); ok=1 list=; if [ -d marks ]; then"
  remote+=" list=\$(find marks -mindepth 1 -maxdepth 1 -regextype posix-extended -type f"
  remote+=" -regex '$mark_name' -printf '%p %s\\n') || ok=0;"
  remote+=" find marks -mindepth 1 -maxdepth 1 -regextype posix-extended"
  remote+=" ! \\( -type f -regex '$mark_name' \\)"
  remote+=" -printf 'hl-recorder: unexpected name in marks/: %p\\n' >&2; fi;"
  remote+=" pc=\$(printf '%s\\n' \"\$have\" | grep -c .);"
  remote+=" server=\$(printf '%s\\n' \"\$list\" | grep -c .);"
  remote+=" { if [ \$ok = 1 ] && [ -d marks ]; then echo marks; fi;"
  remote+=" { printf '%s\\n' \"\$have\"; echo --; printf '%s\\n' \"\$list\"; }"
  remote+=" | LC_ALL=C awk 'd && /$mark_line/ { if (!(\$1 in have)) print; next }"
  remote+=" d { if (NF) print \"hl-recorder: unexpected name in marks/: \" \$0 | \"cat 1>&2\";"
  remote+=" next }"
  remote+=" \$0 == \"--\" { d = 1; next } { have[\$0] = 1 }' | LC_ALL=C sort"
  remote+=" | LC_ALL=C awk -v cap=$max_mark_bytes -v pc=\$pc -v server=\$server"
  remote+=" 'n && s + \$2 > cap { left++; next } { s += \$2; n++; print \$1 } END {"
  remote+=" if (left) print \"hl-recorder: \" left \" more mark hours wait for the next --pull"
  remote+=" (\" n \" now, up to \" cap \" bytes per pull)\" | \"cat 1>&2\";"
  remote+=" if (!n && server > pc) print \"hl-recorder: no mark hour sent, but the server has \""
  remote+=" server \" and the PC \" pc \": check awk and sort here\" | \"cat 1>&2\" }'; }"
  remote+=" | tar -cf - candles --no-recursion --verbatim-files-from -T -;"
  remote+=" s=\$?; if [ \$s -gt 1 ]; then exit \$s; fi; if [ \$ok = 0 ]; then exit 7; fi; exit \$s"
  # north manda solo lo que le falta al PC y un manifiesto de todo lo que tiene. Lo hace
  # hl-send.sh, que va entero en la orden, entre comillas simples para el shell de ops.
  if [[ $server != south ]]; then
    quote="'\\''"
    program=$(< "$here/hl-send.sh")
    remote="exec bash -c '${program//\'/"$quote"}' hl-send /var/lib/hl-recorder"
    remote+=" $max_mark_bytes $max_tar_bytes"
  fi
  set +o pipefail
  pc_has | connect "$remote" \
    | head -c $((max_tar_bytes + 1)) > "$tar"
  pulled=${PIPESTATUS[1]}
  set -o pipefail
  # tar sale con 1 si algo cambió mientras lo leía: el grabador enlazó un archivo nuevo en ese
  # momento. Los ya enlazados no cambian nunca y la ingesta comprueba cada uno entero (el CRC del
  # gzip incluido), así que basta con avisar; el nuevo llegará la próxima vez. Si se llegó al
  # tope, ssh muere al cortarle head: lo juzga la ingesta.
  if (($(stat -c %s "$tar") > max_tar_bytes)); then
    :
  elif ((pulled == 7)); then
    # Lo dice el servidor con su código. north lo dice además en su manifiesto, y sale la ingesta con 7.
    if [[ $server == south ]]; then marks_unread=1; fi
  elif ((pulled == 1)); then
    echo "record-hyperliquid: the server was recording while pulling; the newest file may" \
      "come next time" >&2
  elif ((pulled != 0)); then
    echo "record-hyperliquid: could not pull the server's recordings (exit $pulled);" \
      "nothing recorded" >&2
    exit 2
  fi
  ingest+=(--recorded-tar "$tar")
fi

# -P: sin él, `python -m` pone delante en sys.path el directorio actual, la raíz del checkout, y un
# .py suelto ahí (pandas.py, fuera de lo vigilado) suplantaría lo que importa la ingesta. Sin
# exec, para que la trampa de EXIT borre el tar al acabar.
status=0
uv run --frozen python -P -m cayiforge.data.ingest "${ingest[@]}" || status=$?
# Al final, para que sea lo último que se ve; si la ingesta ya sale con otro código, manda ese.
if ((marks_unread)); then
  echo "WARNING: ops could not list /var/lib/hl-recorder/marks on the server (its error is" \
    "above), so no mark came: check its permissions (docs/servidor.md). The candles did come." >&2
  if ((status == 0)); then status=7; fi
fi
exit "$status"
