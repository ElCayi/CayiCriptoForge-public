#!/usr/bin/env bash
# El lado del servidor de `record-hyperliquid.sh --pull --server north`: manda al PC lo que le falta
# de lo grabado, y un manifiesto de todo. No se instala: el PC se lo pasa a ssh entero en cada pull
# y corre como ops, que solo lee, con las herramientas de Debian 13 (bash, coreutils, findutils,
# mawk y tar).
#
#   hl-send.sh CARPETA MAX_MARK_BYTES MAX_TAR_BYTES < lo que tiene el PC, un nombre por línea
#
# Escribe en su salida un tar. Primero, `manifest.txt`: una línea `<sha256> <tamaño> <nombre>` por
# cada archivo sellado, también los que el PC ya tiene, y al final `end <cuántos>`, para que se note
# si falta algo, con ` marks-unread` detrás si ops no puede listar marks/. Con él, el PC comprueba que nada de lo que ya trajo ha cambiado ni ha desaparecido
# (src/cayiforge/data/delta.py). Después, los archivos que el PC no tiene: del mark, como mucho
# MAX_MARK_BYTES y lo que quepa en MAX_TAR_BYTES con lo demás, las horas más viejas primero; el resto
# (velas, funding, reglas y comisiones), siempre entero: si no cabe, no manda nada.
#
# Sale con 0; con 1 si un archivo cambió mientras tar lo leía (el grabador lo estaba enlazando); con
# 7 si ops no puede listar marks/ (manda lo demás), y con otro código si no pudo.
set -Eeuo pipefail
# Un fallo aquí nunca sale con 1 ni con 7, que dicen otra cosa y dejan que el PC siga.
trap 'exit 2' ERR
export LC_ALL=C

state=$1 max_mark_bytes=$2 max_tar_bytes=$3
cd "$state"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

sort -u > "$work/have"

# Solo entran nombres que lo son enteros: uno plantado con saltos de línea podría formar una línea
# válida del manifiesto o de la lista de tar. De lo demás se avisa y no se manda.
time='[0-9]{8}T[0-9]{6}'
mark="marks/$time\\.[0-9]{3}Z_$time\\.[0-9]{3}Z(-[2-9]|-[1-9][0-9]+)?\\.jsonl\\.gz"
sealed="((candles/[0-9a-z]+|funding|meta|fees)/${time}Z\\.json\\.gz|$mark)"
# Con -ignore_readdir_race, un temporal del grabador que se va mientras se lista no tumba el pull.
list() { # carpeta: el nombre y el tamaño de lo sellado en ella
  find "$1" -ignore_readdir_race -mindepth 1 -regextype posix-extended -type f -regex "$sealed" -printf '%p %s\n'
  find "$1" -ignore_readdir_race -mindepth 1 -regextype posix-extended ! \( -type f -regex "$sealed" \) \
    ! \( -type d -regex 'candles/[0-9a-z]+' \) -printf 'hl-send: unexpected name: %p\n' >&2
}

if [[ ! -d candles ]]; then
  echo "hl-send: there is no $state/candles" >&2
  exit 2
fi
for dir in candles funding meta fees; do
  if [[ -d $dir ]]; then list "$dir"; fi
done > "$work/unsorted"
marks_unread=0
if [[ -d marks ]]; then
  if [[ -r marks && -x marks ]]; then list marks >> "$work/unsorted"; else marks_unread=1; fi
fi
sort -k 1,1 "$work/unsorted" > "$work/sealed" # nombre, tamaño

# El sha256 de todo, en cada pull: es lo que deja al PC comprobar lo que ya tiene sin traerlo.
cut -d ' ' -f 1 "$work/sealed" | tr '\n' '\0' | xargs -0 -r sha256sum -- > "$work/sums"
join -1 2 -2 1 -o 1.1,2.2,0 "$work/sums" "$work/sealed" > "$work/manifest.txt"
count=$(wc -l < "$work/sealed")
if (($(wc -l < "$work/manifest.txt") != count)); then
  echo "hl-send: the manifest does not have the $count sealed files" >&2
  exit 2
fi
echo "end $count$( ((marks_unread)) && echo ' marks-unread')" >> "$work/manifest.txt"

# Lo que el PC no tiene. En el tar, cada archivo ocupa su cabecera de 512 bytes y se redondea a
# bloques de 512; se deja sitio al final del tar.
join -v 1 "$work/sealed" "$work/have" > "$work/missing"
room=$((max_tar_bytes - $(stat -c %s "$work/manifest.txt") - 100000))
awk -v cap="$max_mark_bytes" -v room="$room" -v max="$max_tar_bytes" '
  function blocks(size) { return 512 + int((size + 511) / 512) * 512 }
  FNR == 1 { pass++ }
  pass == 1 { if ($1 !~ /^marks\//) room -= blocks($2); next }
  # Un tar cortado en el tope sería un incidente falso en el PC, el mismo en cada pull.
  FNR == 1 && room < 0 {
    print "hl-send: what the PC lacks, without the mark, does not fit in " max " bytes: nothing sent" \
      " (docs/caducidades.md)" > "/dev/stderr"
    exit 2
  }
  $1 !~ /^marks\// { print $1; next }
  full || sent + $2 > cap && sent || blocks($2) > room { full = 1; next }
  { sent += $2; room -= blocks($2); print $1 }
' "$work/missing" "$work/missing" > "$work/send"

# --verbatim-files-from: ninguna línea puede colar una opción de tar. ustar: sin cabeceras extendidas,
# que el PC rechaza sin abrirlas (`recorded.check_headers`).
status=0
tar --format=ustar -cf - -C "$work" manifest.txt -C "$PWD" --no-recursion --verbatim-files-from \
  -T "$work/send" || status=$?
if ((status <= 1 && marks_unread)); then status=7; fi
exit "$status"
