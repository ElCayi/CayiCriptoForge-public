#!/usr/bin/env bash
# Guarda una foto de los datos de Hyperliquid que no se pueden volver a bajar en la rama `datos-hl` del
# repo, para que, con el push, tengan copia en GitHub (Au-4; docs/datos.md, "La rama datos-hl").
# Es una copia de paso, no la definitiva.
#
#   scripts/snapshot-hl-data.sh [--allow-shrink NOTA]
#
# Qué entra: data/raw/hyperliquid/ entero salvo el mark (marks/ y revoked/marks/: el servidor lo
# conserva hasta un --purge y crece unos 36 MB al mes), los tar de pulls/ que no son de un
# incidente (sus velas ya están en candles/ y su registro en pulls.jsonl, y la ingesta los poda) y
# BLOCKED (un estado: el bloqueo queda en incidents.log); y las series de Hyperliquid del catálogo.
# Lo traído de north (north/) queda fuera, y lo dice.
# Más MANIFEST.sha256, con el sha256 de cada archivo. Van tal cual, no en un tar: git guarda una
# sola vez lo que no cambia de una foto a otra.
#
# Como snapshot-registry.sh: funciona desde cualquier checkout, pero lee siempre los datos del
# worktree principal; hace el commit con un índice temporal, sin tocar el árbol, el índice ni la
# rama de nadie; sin novedades, sale con 0 sin commitear, y nunca hace push
# (`git push origin datos-hl`, sin +: que solo avance).
#
# Se niega (sale con 1, sin commitear):
# - si algo de la foto anterior desaparece o encoge: cada archivo, igual o apartado tal cual en
#   revoked/ (--revoke-since); los registros (.jsonl e incidents.log), empezando byte a byte por los
#   de antes; cada serie del catálogo, abarcando al menos las fechas de antes. Tras un revoke
#   legítimo, --allow-shrink NOTA la guarda igual y apunta la nota y lo que encogió en el commit;
# - si la rama, con toda su historia, pasaría de 100 MiB: es un puente, no un almacén;
# - si gitleaks ve un secreto en lo que va a entrar, o si una ingesta tiene el catálogo.
set -euo pipefail
shopt -s nullglob

note=
if [[ $# -gt 0 ]]; then
  if [[ $1 == --allow-shrink && $# -eq 2 && -n $2 ]]; then
    note=$2
  else
    echo "usage: scripts/snapshot-hl-data.sh [--allow-shrink NOTE]" >&2
    exit 2
  fi
fi

cd "$(dirname "$0")/.."
# La primera entrada es siempre el worktree principal; en un clon, él mismo (snapshot-registry.sh).
main=$(git worktree list --porcelain | sed -n '1s/^worktree //p')
branch=refs/heads/datos-hl
raw=data/raw/hyperliquid
catalog=data/catalog
cap=$((100 * 1024 * 1024)) # bytes de todos los archivos que guarda la rama, historia incluida

if ! command -v gitleaks > /dev/null; then
  echo "snapshot-hl-data: gitleaks is missing (see README.md; with Nix, nix develop)" >&2
  exit 1
fi

# En un clon nuevo solo está la del remoto: sin ella como padre, la foto no compararía con nada.
if ! git rev-parse -q --verify "$branch" > /dev/null &&
  git rev-parse -q --verify refs/remotes/origin/datos-hl > /dev/null; then
  echo "snapshot-hl-data: there is origin/datos-hl but no local datos-hl branch (a new clone?):" \
    "create it with \`git branch datos-hl origin/datos-hl\` and run this again" >&2
  exit 1
fi

if [[ ! -d $main/$raw || ! -f $main/$catalog/.lock ]]; then
  if git rev-parse -q --verify "$branch:$raw" > /dev/null; then
    echo "snapshot-hl-data: no $main/$raw or no catalog, but the datos-hl branch has them: the" \
      "data were lost; restore them (docs/datos.md, \"La rama datos-hl\") instead of saving" >&2
  else
    echo "snapshot-hl-data: no $main/$raw or no catalog in $main: nothing to save" >&2
  fi
  exit 1
fi

work=$(mktemp -d)
# cp -R copia también el solo lectura de pulls/ y reconstructed/: sin u+w, rm no podría borrarlos.
trap 'chmod -R u+w "$work" 2> /dev/null; rm -rf "$work"' EXIT
tree_dir=$work/tree
mkdir -p "$tree_dir/$raw/pulls"

# El mismo bloqueo que la ingesta (catalog.locked, flock): con ella escribiendo, no se copia nada
# a medio escribir ni se espera; ella tampoco espera a esto.
exec {lock}< "$main/$catalog/.lock"
if ! flock -n -s "$lock"; then
  echo "snapshot-hl-data: the catalog is locked (an ingest is running?); nothing saved" >&2
  exit 1
fi

for path in "$main/$raw"/*; do
  case ${path##*/} in
    marks | pulls | BLOCKED) ;;
    north)
      echo "snapshot-hl-data: NOTE: $raw/north is NOT in the snapshot" \
        "(docs/datos.md, \"Lo de north\")"
      ;;
    *) cp -R "$path" "$tree_dir/$raw/" ;;
  esac
done
rm -rf "$tree_dir/$raw/revoked/marks"
# De pulls/, solo la evidencia de cada incidente, que la ingesta no poda nunca.
if [[ -f $main/$raw/pulls.jsonl ]]; then
  while IFS= read -r tar; do
    if [[ ! $tar =~ ^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{64}\.tar$ || ! -f $main/$raw/pulls/$tar ]]; then
      echo "snapshot-hl-data: pulls.jsonl names the incident evidence $tar, but it is not in" \
        "$main/$raw/pulls; nothing saved" >&2
      exit 1
    fi
    cp "$main/$raw/pulls/$tar" "$tree_dir/$raw/pulls/"
  done < <(grep -E '"event": ?"incident"' "$main/$raw/pulls.jsonl" |
    sed -nE 's/.*"tar": ?"([^"]*)".*/\1/p' | sort -u)
fi
for dir in "$main/$catalog"/data/*/BTC-USD-PERP.HYPERLIQUID*; do
  pending=("$dir"/*.parquet.new)
  if [[ ${#pending[@]} -gt 0 ]]; then
    echo "snapshot-hl-data: ${dir#"$main/"} has a rewrite left half done (*.parquet.new): the" \
      "next ingest finishes it; nothing saved" >&2
    exit 1
  fi
  mkdir -p "$tree_dir/${dir#"$main/"}"
  cp "$dir"/*.parquet "$tree_dir/${dir#"$main/"}/"
done
flock -u "$lock"

# Los temporales de una escritura a medias (empiezan por punto) no van, y nada que no sea un
# archivo normal: en estos datos no hay symlinks.
find "$tree_dir" -name '.*' -prune -exec rm -rf {} +
odd=$(find "$tree_dir" ! -type d ! -type f)
if [[ -n $odd ]]; then
  echo "snapshot-hl-data: these are not regular files; nothing saved:" >&2
  echo "${odd//"$tree_dir/"/}" >&2
  exit 1
fi
(cd "$tree_dir" && find data -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum) \
  > "$tree_dir/MANIFEST.sha256"

# El commit, con un índice temporal sobre ese árbol, en el .git común a todos los worktrees.
git_dir=$(git -C "$main" rev-parse --path-format=absolute --git-common-dir)
config=$PWD/.gitleaks.toml
export GIT_DIR=$git_dir GIT_INDEX_FILE=$work/index GIT_WORK_TREE=$tree_dir
git -C "$tree_dir" add -A -f .
tree=$(git write-tree)

parent=$(git rev-parse -q --verify "$branch" || true)
shrunk=()
if [[ -n $parent ]]; then
  if [[ $(git rev-parse "$parent^{tree}") == "$tree" ]]; then
    echo "snapshot-hl-data: nothing new since $(git rev-parse --short "$parent")"
    exit 0
  fi
  if ! git cat-file -e "$parent:MANIFEST.sha256" 2> /dev/null; then
    echo "snapshot-hl-data: the datos-hl branch has no MANIFEST.sha256: it was not made by this" \
      "script; nothing saved" >&2
    exit 1
  fi

  # Lo que hay ahora, ruta → blob.
  declare -A now
  while IFS= read -r -d '' entry; do
    meta=${entry%%$'\t'*}
    now[${entry#*$'\t'}]=${meta##* }
  done < <(git ls-tree -r -z "$tree" -- "$raw")

  while IFS= read -r -d '' entry; do
    path=${entry#*$'\t'} meta=${entry%%$'\t'*}
    blob=${meta##* } rel=${path#"$raw"/}
    if [[ $rel != */* && ($rel == *.jsonl || $rel == incidents.log) ]]; then
      # Los registros solo crecen: la misma comparación que snapshot-registry.sh.
      if [[ -z ${now[$path]:-} ]]; then
        shrunk+=("$path: gone")
        continue
      fi
      git cat-file blob "$blob" > "$work/before"
      if ! cmp -s -n "$(wc -c < "$work/before")" "$work/before" "$tree_dir/$path"; then
        shrunk+=("$path: does not start with the previous snapshot (a line edited or removed)")
      fi
      continue
    fi
    moved=$raw/revoked/$rel
    if [[ ${now[$path]:-} != "$blob" && ${now[$moved]:-} != "$blob" ]]; then
      shrunk+=("$path: changed or gone")
    fi
  done < <(git ls-tree -r -z "$parent" -- "$raw")

  # Cada serie del catálogo se reescribe entera en cada ingesta, con sus fechas en el nombre
  # (<primera>_<última>.parquet): tiene que abarcar al menos las de antes. Un hueco por dentro no
  # se ve aquí. La definición del instrumento cambia de nombre en cada ingesta y no cuenta.
  span() { # commit, carpeta de una serie: "<primera> <última>" de sus parquet
    git ls-tree --name-only "$1" -- "$2/" |
      sed -nE 's|.*/([^/_]+)_([^/_]+)\.parquet$|\1 \2|p' |
      awk 'NR == 1 || $1 < s { s = $1 } NR == 1 || $2 > e { e = $2 } END { if (NR) print s, e }'
  }
  while IFS= read -r series; do
    [[ $series == */crypto_perpetual/* ]] && continue
    read -r first last <<< "$(span "$parent" "$series")"
    read -r first_now last_now <<< "$(span "$tree" "$series")" || true
    if [[ -z ${first_now:-} ]]; then
      shrunk+=("$series: gone")
    elif [[ $first_now > $first || $last_now < $last ]]; then
      shrunk+=("$series: covered $first..$last, now $first_now..$last_now")
    fi
  done < <(git ls-tree -r --name-only "$parent" -- "$catalog/data" | sed 's|/[^/]*$||' | sort -u)

  if [[ ${#shrunk[@]} -gt 0 && -z $note ]]; then
    echo "snapshot-hl-data: these data only grow, but since the last snapshot they shrank or" \
      "changed; nothing saved (after a legitimate --revoke-since, --allow-shrink NOTE):" >&2
    printf '%s\n' "${shrunk[@]}" >&2
    exit 1
  fi
fi

files=$(git ls-tree -r "$tree" | wc -l)
size=$(git ls-tree -r -l "$tree" | awk '{ s += $4 } END { print s + 0 }')
message="datos-hl: $files archivos, $((size / 1024)) KiB, $(date -u +%Y-%m-%dT%H:%MZ)"
if [[ ${#shrunk[@]} -gt 0 ]]; then
  message+=$'\n\n'"Encoge, con --allow-shrink: $note"$'\n'$(printf -- '- %s\n' "${shrunk[@]}")
fi
commit=$(git commit-tree "$tree" ${parent:+-p "$parent"} -m "$message")

# Todo lo que la rama guardaría, cada archivo distinto una vez (lo que ocupa en GitHub, sin
# comprimir: velas en gz y parquet apenas se comprimen más).
total=$(git rev-list --objects "$commit" | cut -d' ' -f1 |
  git cat-file --batch-check='%(objecttype) %(objectsize)' |
  awk '$1 == "blob" { s += $2 } END { print s + 0 }')
if ((total > cap)); then
  echo "snapshot-hl-data: with this snapshot the datos-hl branch would hold" \
    "$((total / 1024 / 1024)) MiB with its history, over the $((cap / 1024 / 1024)) MiB cap: it is" \
    "a small snapshot (docs/datos.md), not a store; nothing saved" >&2
  exit 1
fi

# Lo último: no entra ningún secreto (los tar de pulls/ vienen del servidor; dentro, gz).
if ! gitleaks --config "$config" --redact --no-banner --verbose --log-level warn \
  --ignore-gitleaks-allow --max-archive-depth 3 dir "$tree_dir" >&2; then
  echo "snapshot-hl-data: gitleaks found something that looks like a secret (above); nothing" \
    "saved" >&2
  exit 1
fi

# Con el valor de antes: si otro movió la rama entre medias, falla en vez de pisarlo.
git update-ref -m "snapshot-hl-data" "$branch" "$commit" "${parent:-}"
echo "snapshot-hl-data: $(git rev-parse --short "$commit") ${message%%$'\n'*}" \
  "($((total / 1024)) KiB with its history)"
