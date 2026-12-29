#!/usr/bin/env bash
# Puerta de calidad: secretos, lint, formato, tipos y tests, y además la interfaz del panel (lint,
# formato, contraste de colores, tipos y compilación). Funciona con uv, node, pnpm y gitleaks a
# secas, sin Nix.
set -euo pipefail
# Nunca el badge de Healthchecks.io de quien lanza la puerta (README, "Secretos"): nada de aquí lo
# usa, y así ni pnpm y vite ni uv, que corren código de dependencias, lo heredan.
unset CAYIFORGE_HEALTHCHECKS_BADGE
cd "$(dirname "$0")/.."

for tool in uv node pnpm gitleaks; do
  if ! command -v "$tool" > /dev/null; then
    echo "check.sh: $tool is missing (see README.md; with Nix, nix develop)" >&2
    exit 1
  fi
done

# Que ninguna clave acabe en git: toda la historia (todas las ramas y el stash), lo preparado, lo
# no preparado y los archivos nuevos que git no ignora, uno a uno. Lo ignorado (data/, runs/,
# .venv...) no lo recorre. --redact: dice dónde, nunca el secreto. Un falso positivo va por su
# huella a .gitleaksignore; --ignore-gitleaks-allow impide taparlo con un comentario en el código.
if ! git rev-parse --is-inside-work-tree > /dev/null 2>&1; then
  echo "check.sh: not a git checkout, so it cannot look for secrets with gitleaks" >&2
  exit 1
fi
leaks=(gitleaks --config .gitleaks.toml --redact --no-banner --verbose --log-level warn
  --ignore-gitleaks-allow)
# Las opciones de git log que usa gitleaks por defecto, más el diff de cada merge contra su primer
# padre: sin él no ve lo que solo está en un merge, como un cambio sin preparar guardado en el
# stash.
history="--all --full-history --diff-filter=tuxdb --diff-merges=first-parent"
"${leaks[@]}" git --log-opts="$history" .
"${leaks[@]}" git --pre-commit --staged .
"${leaks[@]}" git --pre-commit .
git ls-files -z --others --exclude-standard | xargs -0 -r -n 1 "${leaks[@]}" dir --

# La espera de pyproject.toml (exclude-newer), antes de que ningún `uv run` instale el lock: uv
# solo la aplica al resolver, así que se comprueba que el lock sale de ella y la edad de cada
# archivo, por si se editó a mano (README.md, sección del lockfile).
uv lock --check --offline
uv run --no-project --python '>=3.12' python -I scripts/lock_age.py
# Lo mismo con el Rust de server/*/: todo de crates.io, con su fecha apuntada y 7 días cumplidos.
uv run --no-project --python '>=3.12' python -I scripts/cargo_lock_age.py
# Ese Rust solo se compila en el sandbox de Nix, sin red ni $HOME, y su checkPhase pasa los tests
# y el formato (flake.nix). Con el sandbox apagado (o `relaxed`), el build.rs de una crate correría
# con red y con el usuario de quien lanza la puerta: entonces, no. Sin nix no se puede: se dice y
# se sigue, porque el repo arranca sin él.
if command -v nix > /dev/null; then
  sandbox=$(nix config show sandbox 2> /dev/null || true)
  if [[ $sandbox != true ]]; then
    echo "check.sh: nix says sandbox = ${sandbox:-"?"}, and the Rust of server/ is only built" \
      "with sandbox = true (server/cayi-notify/README.md)" >&2
    exit 1
  fi
  # Uno tras otro: los dos a la vez no caben en la memoria de cualquier PC.
  nix build .#cayi-notify --no-link
  nix build .#cayi-recorder --no-link
else
  echo "check.sh: nix is missing, so the Rust of server/ is NOT built or tested" >&2
fi

# El devShell de Nix pone en RUFF, BASEDPYRIGHT y BIOME_BINARY binarios que NixOS puede ejecutar
# (README.md, "Con Nix"). Vienen de nixpkgs y no de los lockfiles: si su versión se aparta de la
# fijada, el lint, el formato y los tipos que acepta esta puerta difieren de los de los demás.
same_version() { # nombre, versión fijada, binario
  local output found
  if ! output=$("$3" --version 2>&1); then
    echo "check.sh: cannot read the version of $1 ($3 --version fails): $output" >&2
    exit 1
  fi
  found=$(grep -oE '[0-9]+\.[0-9]+\.[0-9]+' <<< "$output" | head -n 1 || true)
  if [[ $found != "$2" ]]; then
    echo "check.sh: $1 is ${found:-"?"} but $2 is pinned; match them (README.md, \"Con Nix\")" >&2
    exit 1
  fi
}
pyproject_pin() { # paquete: la versión tras su "==" en pyproject.toml
  sed -n "s/.*\"$1==\([^\"]*\)\".*/\1/p" pyproject.toml
}
if [[ -n ${RUFF:-} ]]; then
  same_version RUFF "$(pyproject_pin ruff)" "$RUFF"
fi
if [[ -n ${BASEDPYRIGHT:-} ]]; then
  same_version BASEDPYRIGHT "$(pyproject_pin basedpyright)" "$BASEDPYRIGHT"
fi
if [[ -n ${BIOME_BINARY:-} ]]; then
  pinned=$(node -p "require('./web/package.json').devDependencies['@biomejs/biome']")
  same_version BIOME_BINARY "$pinned" "$BIOME_BINARY"
fi

# Sin el devShell, el ruff y el basedpyright fijados en uv.
read -r -a ruff <<< "${RUFF:-uv run --frozen ruff}"
read -r -a basedpyright <<< "${BASEDPYRIGHT:-uv run --frozen basedpyright}"

"${ruff[@]}" check .
"${ruff[@]}" format --check .
# basedpyright lee los paquetes del python del entorno de uv, esté donde esté
# (UV_PROJECT_ENVIRONMENT); sin --pythonpath preferiría .venv si existe. `uv run` además lo deja al
# día. Solo fallan los errores que no están en .basedpyright/baseline.json; los arreglados los
# quita él solo, y hay que commitear ese cambio.
py=$(uv run --frozen python -c "import sys; print(sys.executable)")
"${basedpyright[@]}" --pythonpath "$py"
# Una entrada que sobra por un error arreglado taparía en silencio uno nuevo de la misma forma.
if git rev-parse --is-inside-work-tree > /dev/null 2>&1 \
  && ! git diff --quiet -- .basedpyright/baseline.json; then
  echo "check.sh: basedpyright updated .basedpyright/baseline.json; git add it with the fix" >&2
  exit 1
fi
# Sin catálogo, los runs de referencia se saltan, y pytest lo dice en una línea antes de su resumen
# (REFERENCE RUNS SKIPPED, tests/conftest.py): entonces un "mismo resultado" no queda demostrado.
# En dos procesos a la vez, que tardan parecido: los de los servidores, casi todo bash y esperas, y el
# resto. El segundo son todos menos esos: un archivo nuevo entra solo, y uno de la lista que ya no
# exista hace fallar al primero. La salida del primero sale entera al final. Sin memoria de sobra, o
# si no se sabe cuánta hay, uno detrás de otro.
server_tests=(tests/test_cayi_alarms_root.py tests/test_cayi_recorder.py
  tests/test_cayi_recorder_mark.py tests/test_deploy_host.py tests/test_deploy_recorders.py
  tests/test_host_setup.py tests/test_pull_north.py tests/test_pull_south.py)
server_log=$(mktemp)
server_pid=
# Con Ctrl-C o si algo falla antes, el que corre detrás no se queda suelto.
stop_server_tests() {
  if [[ -n $server_pid ]]; then
    kill "$server_pid" 2> /dev/null || true
    wait "$server_pid" 2> /dev/null || true
  fi
  rm -f "$server_log"
}
trap stop_server_tests EXIT
meminfo=/proc/meminfo
needed=5632 # MiB: los dos juntos llegan a 2,3 GiB, y quedan 3 para lo demás (medido, dic-2026)
free=0
if [[ -r $meminfo ]]; then
  while read -r key kib _; do
    if [[ $key == MemAvailable: ]]; then free=$((kib / 1024)); fi
  done < "$meminfo"
fi
others=0 servers=0
# Sin caché propia: la de pytest es un archivo, y la escribirían los dos.
uv run --frozen pytest -q -p no:cacheprovider "${server_tests[@]}" < /dev/null \
  > "$server_log" 2>&1 &
server_pid=$!
if ((free < needed)); then
  echo "check.sh: $free MiB of free memory, under $needed: the tests go one half after the other," \
    "which takes about twice as long"
  wait "$server_pid" || servers=$?
  server_pid=
fi
uv run --frozen pytest -q "${server_tests[@]/#/--ignore=}" || others=$?
if [[ -n $server_pid ]]; then
  wait "$server_pid" || servers=$?
  server_pid=
fi
echo "== the tests of the servers"
cat "$server_log"
if ((others || servers)); then
  echo "check.sh: tests failed (servers: exit $servers; the rest: exit $others)" >&2
  exit 1
fi
pnpm --dir web install --frozen-lockfile
# Biome: lint y formato. El BIOME_BINARY del devShell le da un binario que NixOS puede ejecutar.
pnpm --dir web lint
# Contraste de los colores del tema, con y sin un filtro de luz azul (web/test/).
pnpm --dir web test
# tsc (estricto) y vite: la compilación falla con cualquier error de tipos.
pnpm --dir web build
