#!/usr/bin/env bash
# Compila la interfaz y arranca el panel en http://127.0.0.1:$PANEL_PORT (5173 si no hay); Ctrl-C
# lo para. Sin Nix necesita uv, node y pnpm >= 11. Los argumentos van al servidor (`--root DIR`);
# sin él, lee los runs del worktree principal, también desde un worktree.
#
# La URL del badge de Healthchecks.io (CAYIFORGE_HEALTHCHECKS_BADGE, docs/panel.md) se lee solo del
# entorno y se le pasa solo al panel: pnpm y `uv sync`, que corren código de dependencias, no la
# heredan. Eso no se la esconde: un script de dependencias que la busque puede leerla del entorno
# con que arrancó este proceso, su padre (/proc/<pid>/environ), así que para un secreto de más
# valor este patrón no basta. Aquí no se lee ningún archivo de secretos ni se llama a secretspec,
# que sin proveedor se niega a arrancar: quien quiera el badge envuelve el lanzamiento desde fuera
# (README, "Secretos").
set -euo pipefail
cd "$(dirname "$0")/.."

# worktree-ports escribe aquí el puerto de cada worktree (en el principal y en un clon no existe),
# pero manda el PANEL_PORT del entorno, para cambiarlo sin editar ese archivo. Del archivo se lee
# solo PANEL_PORT, y como texto: con `source`, cualquier otra variable escrita en él (el badge)
# llegaría a pnpm y a la traza. Si trae un PANEL_PORT escrito de otra forma (comillas, `export`, un
# fin de línea de Windows), se para: seguir sería arrancar en el 5173, el del panel de Cayi.
if [[ -z ${PANEL_PORT:-} && -f .env.worktree ]]; then
  port=$(sed -n 's/^PANEL_PORT=\([1-9][0-9]\{0,4\}\)$/\1/p' .env.worktree | tail -n 1)
  if [[ -n $port ]]; then
    export PANEL_PORT=$port
  elif grep -q '^[^#]*PANEL_PORT' .env.worktree; then
    echo "panel.sh: cannot read PANEL_PORT in .env.worktree (expected PANEL_PORT=<number>)" >&2
    exit 1
  fi
fi

# Sin traza mientras se guarda y se pasa la URL: `bash -x` la escribiría. Lo que sí se traza no la
# lleva.
tracing=
if [[ $- == *x* ]]; then
  tracing=1
  set +x
fi
badge=${CAYIFORGE_HEALTHCHECKS_BADGE:-}
unset CAYIFORGE_HEALTHCHECKS_BADGE
if [[ -n $tracing ]]; then
  set -x
fi
pnpm --dir web install --frozen-lockfile
pnpm --dir web build
# Las dependencias de Python se instalan aquí, todavía sin la URL. Después, `--no-sync`: sin él,
# `uv run` volvería a sincronizar con la URL ya puesta, y si pyproject.toml cambió entre medias
# reconstruiría el paquete con ella a la vista (docs/panel.md).
uv sync --frozen
set +x
if [[ -n $badge ]]; then
  export CAYIFORGE_HEALTHCHECKS_BADGE=$badge
fi
# `--no-env-file`: uv cargaría en el panel un archivo `.env` si quien lo lanza llevara UV_ENV_FILE.
exec uv run --frozen --no-sync --no-env-file python -m cayiforge.panel "$@"
