#!/usr/bin/env bash
# Guarda una foto del registro de pruebas (trials/), de los espacios del panel (workspaces/) y de sus
# dibujos con su diario (drawings/, drawings-journal/; panel/drawings.py) en la
# rama `registro` del repo, para que tengan historial y, con el push, copia en GitHub (Cop-a, Reg-b;
# docs/equipo.md, "Push").
#
#   scripts/snapshot-registry.sh
#
# Funciona sin Claude Code y desde cualquier checkout del repo: lee siempre los del worktree
# principal, donde viven. La rama no se saca nunca en ningún worktree: el commit se hace con un
# índice temporal (write-tree, commit-tree, update-ref), sin tocar el árbol, el índice ni la rama
# de nadie. Los archivos de verdad, los del principal, siguen ignorados por git, así que un reset
# o un stash no los tocan.
#
# Se niega (sale con 1, sin commitear) si el registro no sale de la foto anterior solo añadiendo:
# su trials.jsonl tiene que empezar por el de antes, byte a byte, y cada returns/ de antes tiene que
# seguir igual. Lo mismo con la cadena de la incubación (incubation.jsonl: bandas, arranques y
# veredictos; Inc-2), que entra en la foto desde que existe: si la foto anterior la tenía, sigue
# ahí y empieza por ella. El camino diario de cada banda (band-days/, uno por congelada; §3 del
# run 41), como returns/: solo archivos nuevos, ninguno cambia ni desaparece. Los espacios sí
# cambian (renombrar, borrar): van tal cual. Sin novedades, sale con 0 sin commitear. Avisa, sin
# negarse, si trials/ en la foto pasa de 200 MB (GitHub pide repos de menos de 1 GB). Nunca hace
# push: `git push origin registro` (sin +, que solo avance).
set -euo pipefail

cd "$(dirname "$0")/.."
# La primera entrada es siempre el worktree principal; en un clon, él mismo. sed lee toda la
# salida: con head, git moriría por SIGPIPE en cuanto la lista pasara de unos 4 KB.
main=$(git worktree list --porcelain | sed -n '1s/^worktree //p')
branch=refs/heads/registro
log=trials/trials.jsonl
chain=trials/incubation.jsonl

# En un clon nuevo solo está la del remoto: sin ella como padre, la foto no compararía con nada.
if ! git rev-parse -q --verify "$branch" > /dev/null &&
  git rev-parse -q --verify refs/remotes/origin/registro > /dev/null; then
  echo "snapshot-registry: there is origin/registro but no local registro branch (a new clone?):" \
    "create it with \`git branch registro origin/registro\` and run this again" >&2
  exit 1
fi

if [[ ! -f $main/$log ]]; then
  if git rev-parse -q --verify "$branch:$log" > /dev/null; then
    echo "snapshot-registry: no $main/$log, but the registro branch has one: the registry was" \
      "lost; restore it (docs/backtest.md, \"Su copia\") instead of saving an empty one" >&2
  else
    echo "snapshot-registry: no $main/$log: nothing to save" >&2
  fi
  exit 1
fi

# Lo que se guarda, en un árbol temporal.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir "$work/tree"
# Primero el registro, con el candado de quien apunta (trials.append): solo líneas enteras. Luego
# returns/: cada uno se escribe antes que su línea, así que están todos los que nombra.
mkdir "$work/tree/trials"
flock -s "$main/$log" cp "$main/$log" "$work/tree/$log"
# La cadena de la incubación, si ya hay alguna, con su mismo candado (band.append). Vacía (un
# corte entre crearla y escribir su primera línea), no: guardada así, band.not_lost la contaría
# como perdida (revisor del 4b, m-2).
if [[ -s $main/$chain ]]; then
  flock -s "$main/$chain" cp "$main/$chain" "$work/tree/$chain"
fi
if [[ -d $main/trials/returns ]]; then
  cp -R "$main/trials/returns" "$work/tree/trials/returns"
fi
# Cada uno se escribe entero (un .tmp con punto, cambiado por él) antes que la línea de su banda.
if [[ -d $main/trials/band-days ]]; then
  cp -R "$main/trials/band-days" "$work/tree/trials/band-days"
fi
# Los espacios y sus dibujos cambian (renombrar, borrar, mover un dibujo): van tal cual, como los
# deja el panel. El diario de los dibujos solo crece, pero se guarda igual, entero.
for shelf in workspaces drawings drawings-journal; do
  if [[ -d $main/$shelf ]]; then
    cp -R "$main/$shelf" "$work/tree/$shelf"
  fi
done
# Los temporales de una escritura a medias (empiezan por punto) no van.
find "$work/tree" -name '.*' -prune -exec rm -rf {} +

# El commit, con un índice temporal sobre ese árbol, en el .git común a todos los worktrees.
git_dir=$(git -C "$main" rev-parse --path-format=absolute --git-common-dir)
export GIT_DIR=$git_dir GIT_INDEX_FILE=$work/index GIT_WORK_TREE=$work/tree
git -C "$work/tree" add -A -f .
tree=$(git write-tree)

# Desde la foto anterior, el registro solo puede haber crecido.
parent=$(git rev-parse -q --verify "$branch" || true)
if [[ -n $parent ]]; then
  if [[ $(git rev-parse "$parent^{tree}") == "$tree" ]]; then
    echo "snapshot-registry: nothing new since $(git rev-parse --short "$parent")"
    exit 0
  fi
  if ! git cat-file -e "$parent:$log" 2> /dev/null; then
    echo "snapshot-registry: the registro branch has no $log: it was not made by this script;" \
      "nothing saved" >&2
    exit 1
  fi
  # La misma comparación hacen freeze.not_grown al congelar y timestamp.pushed al incubar (contra
  # la foto de GitHub): si cambia aquí, también allí. La cadena de la incubación, solo si la foto
  # anterior ya la tenía, y no vacía (las de antes de no copiarla vacía): perdida entera tampoco
  # pasa (el cmp falla sin el archivo).
  for file in "$log" "$chain"; do
    if ! git cat-file -e "$parent:$file" 2> /dev/null ||
      [[ $(git cat-file -s "$parent:$file") == 0 ]]; then
      continue
    fi
    git cat-file blob "$parent:$file" > "$work/before.jsonl"
    if ! cmp -s -n "$(wc -c < "$work/before.jsonl")" "$work/before.jsonl" "$work/tree/$file"; then
      echo "snapshot-registry: $file does not start with the previous snapshot: a line was" \
        "edited, removed or the file was replaced or lost; nothing saved" >&2
      exit 1
    fi
  done
  # Cada returns/ y cada band-days/ de antes, con el mismo contenido (mismo blob) en la nueva.
  for folder in trials/returns trials/band-days; do
    changed=$(comm -23 <(git ls-tree -r "$parent" -- "$folder" | sort) \
      <(git ls-tree -r "$tree" -- "$folder" | sort))
    if [[ -n $changed ]]; then
      echo "snapshot-registry: these files of $folder changed or disappeared; nothing saved:" >&2
      echo "$changed" >&2
      exit 1
    fi
  done
fi

# El aviso de tamaño: lo que pesa trials/ en la foto, en KiB (du -k, también fuera de GNU).
size=$(du -sk "$work/tree/trials" | cut -f 1)
if ((size > 200 * 1024)); then
  echo "snapshot-registry: warning: trials/ weighs $((size / 1024)) MB in this snapshot, more" \
    "than 200 MB (GitHub warns at 50 MB per file and wants repos under 1 GB): tell Cayi" >&2
fi

lines=$(wc -l < "$work/tree/$log")
message="registro: $lines líneas en $log, $(date -u +%Y-%m-%dT%H:%MZ)"
commit=$(git commit-tree "$tree" ${parent:+-p "$parent"} -m "$message")
# Con el valor de antes: si otro movió la rama entre medias, falla en vez de pisarlo.
git update-ref -m "snapshot-registry" "$branch" "$commit" "${parent:-}"
echo "snapshot-registry: $(git rev-parse --short "$commit") $message"
