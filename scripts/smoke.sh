#!/usr/bin/env bash
# La prueba de humo del panel de una vez: compila la interfaz, arranca un panel propio en
# $PANEL_PORT, pasa web/smoke.mjs y para el panel, pase lo que pase. Sale con lo que salga
# smoke.mjs. Necesita lo mismo que panel.sh y además `chromium` en el PATH, que el devShell no trae.
#
#   nix develop -c ./scripts/smoke.sh [--trials-demo] <run> <otro run> [dir_capturas]
#
# El puerto, de PANEL_PORT (del entorno y, si no, de .env.worktree), nunca el 5173 (el panel de
# Cayi). Los runs, los que elija el panel (python -m cayiforge.panel: en un worktree, los del
# principal). Con --trials-demo, el panel lee un registro de pruebas de ejemplo recién
# escrito en un temporal (scripts/trials_demo.py, nunca el real), y la vista de pruebas tiene que
# enseñar familias en can, wait, cannot y frozen, copiar el comando, cambiar de fila y abrir un
# run. Los estantes del panel (los espacios de trabajo, panel/shelves.py) van siempre en un
# temporal propio, con o sin --trials-demo, que se borra al acabar: la prueba guarda, renombra y
# borra espacios, y nunca debe tocar los de Cayi (docs/panel.md). El estado del servidor en la
# barra (panel/health.py): sin --trials-demo, el panel arranca sin el badge de Healthchecks.io y la
# barra no lo enseña; con él, arranca con scripts/smoke_panel.py, que llama a la misma `main` del
# panel contra un Healthchecks.io falso, y smoke.mjs le hace pasar por cada estado.
set -euo pipefail
# Nunca el badge de Healthchecks.io de quien lanza la prueba: ni se enseña ni se pide fuera, y ni
# pnpm (que corre scripts de dependencias) ni uv lo heredan.
unset CAYIFORGE_HEALTHCHECKS_BADGE

trials_demo=
if [[ ${1:-} == --trials-demo ]]; then
  trials_demo=1
  shift
fi
if [[ $# -lt 2 ]]; then
  echo "usage: scripts/smoke.sh [--trials-demo] <run_id> <other_run_id> [shots_dir]" >&2
  exit 2
fi
# Tras el cd, una ruta relativa cambiaría de sitio.
if [[ -n ${3:-} && $3 != /* ]]; then
  set -- "$1" "$2" "$PWD/$3"
fi
cd "$(dirname "$0")/.."

# El PANEL_PORT del entorno manda sobre el de .env.worktree, para cambiarlo sin editar ese archivo.
# Del archivo se lee solo PANEL_PORT, y como texto: con `source`, cualquier otra variable escrita
# en él llegaría a pnpm y al panel.
port=${PANEL_PORT:-}
if [[ -z $port && -f .env.worktree ]]; then
  port=$(sed -n 's/^PANEL_PORT=\([0-9]\{1,5\}\)$/\1/p' .env.worktree | tail -n 1)
fi
# Como número y no como texto: Python acepta también "05173" o " 5173".
if ! [[ $port =~ ^[1-9][0-9]*$ ]] || ((port == 5173)); then
  echo "smoke.sh: set PANEL_PORT to a free port other than 5173 (Cayi's panel)" >&2
  exit 1
fi
# /dev/tcp es de bash: comprueba si algo acepta conexiones sin depender de ss ni de nc.
listening() {
  (exec 3<> "/dev/tcp/127.0.0.1/$port") 2> /dev/null
}

pnpm --dir web install --frozen-lockfile
pnpm --dir web build
# El python del entorno y no `uv run`, para que el PID que se para sea el del servidor.
py=$(uv run --frozen python -c "import sys; print(sys.executable)")
panel_pid=
demo=
shelves=
cleanup() {
  if [[ -n $panel_pid ]]; then
    kill "$panel_pid" 2> /dev/null
    wait "$panel_pid" 2> /dev/null || true
  fi
  # runs/ y data/ son enlaces: rm -r los quita sin entrar en ellos.
  if [[ -n $demo ]]; then
    rm -rf -- "$demo"
  fi
  if [[ -n $shelves ]]; then
    rm -rf -- "$shelves"
  fi
}
trap cleanup EXIT
shelves=$(mktemp -d "${TMPDIR:-/tmp}/cayiforge-shelves.XXXXXX")
export SMOKE_SHELVES=$shelves
panel_args=(--shelves-root "$shelves")
if [[ -n $trials_demo ]]; then
  demo=$(mktemp -d "${TMPDIR:-/tmp}/cayiforge-trials-demo.XXXXXX")
  "$py" scripts/trials_demo.py "$demo" >&2
  panel_args+=(--root "$demo" --trials "$demo/trials")
  export SMOKE_TRIALS_EXPECT=can,wait,cannot,frozen
fi
launch=(-m cayiforge.panel)
if [[ -n $trials_demo ]]; then
  export SMOKE_BADGE_STATE=$demo/badge-state
  echo up > "$SMOKE_BADGE_STATE"
  launch=(scripts/smoke_panel.py)
fi
# Un panel viejo en el puerto haría pasar la prueba contra otro código. Se mira justo antes de
# arrancar, no antes de compilar, para que el hueco en que otro puede ocuparlo sea mínimo.
if listening; then
  echo "smoke.sh: port $port is already in use; stop that panel first" >&2
  exit 1
fi
PANEL_PORT=$port "$py" "${launch[@]}" "${panel_args[@]}" &
panel_pid=$!

# Hasta 20 s a que escuche, pero sin esperar si el servidor ya ha muerto.
for _ in $(seq 100); do
  if listening || ! kill -0 "$panel_pid" 2> /dev/null; then
    break
  fi
  sleep 0.2
done
if ! listening; then
  echo "smoke.sh: the panel is not listening on port $port" >&2
  exit 1
fi
# Que alguien escuche no basta: si otro ocupó el puerto en ese hueco, el nuestro murió al
# arrancar. Sin ss, al menos que siga vivo. (grep sin -q: con pipefail, cortar a ss fallaría.)
ours() {
  if command -v ss > /dev/null; then
    ss -ltnpH "sport = :$port" | grep "pid=$panel_pid," > /dev/null
  else
    kill -0 "$panel_pid" 2> /dev/null
  fi
}
if ! ours; then
  echo "smoke.sh: something else is listening on port $port, not this panel" >&2
  exit 1
fi
echo "smoke.sh: panel on port $port" >&2
node web/smoke.mjs "http://127.0.0.1:$port" "$@"
