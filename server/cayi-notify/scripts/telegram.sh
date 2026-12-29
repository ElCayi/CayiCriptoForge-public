#!/usr/bin/env bash
# El destino de Telegram de cayi-notify: llama a un método de la API de Bot con lo que recibe por
# stdin (el cuerpo JSON, ya hecho por el repartidor) y deja la respuesta en stdout.
#
#   telegram.sh sendMessage|getUpdates|answerCallbackQuery < cuerpo.json
#
# El token se lee solo aquí, de $CREDENTIALS_DIRECTORY/telegram-token (LoadCredential= de
# systemd), y nunca va en argv, en el entorno ni en un error: la URL llega a curl por un `-K` de
# una sustitución de proceso, que escribe printf (un builtin de bash, sin proceso propio), y lo
# que curl dice por stderr se filtra antes de salir. Nunca -v ni --write-out con la URL.
set -euo pipefail

method=${1:-}
case $method in
  sendMessage | getUpdates | answerCallbackQuery) ;;
  *)
    echo "telegram.sh: unknown method" >&2
    exit 2
    ;;
esac

if [[ -z ${CREDENTIALS_DIRECTORY:-} || ! -r $CREDENTIALS_DIRECTORY/telegram-token ]]; then
  echo "telegram.sh: no telegram-token credential (LoadCredential=)" >&2
  exit 2
fi
# $(<archivo) lo lee bash sin lanzar cat.
token=$(< "$CREDENTIALS_DIRECTORY/telegram-token")
token=${token%$'\n'}
# La forma de un token de BotFather; así no puede romper la línea de configuración de curl.
if [[ ! $token =~ ^[0-9]{1,20}:[A-Za-z0-9_-]{20,100}$ ]]; then
  echo "telegram.sh: the telegram-token credential does not look like a bot token" >&2
  exit 2
fi

# Lo que curl diga por stderr sale sin el token, una línea corta cada vez.
scrub() {
  local line
  while IFS= read -r line || [[ -n $line ]]; do
    line=${line//"$token"/"<token>"}
    printf 'telegram.sh: %s\n' "${line:0:300}" >&2
  done
}

# -q, siempre el primero: curl no lee ningún .curlrc, cuyo `proxy` o `trace-ascii` no pasaría
# por el filtro.
status=0
{
  curl -q --silent --show-error --max-time 20 --proto '=https' --tlsv1.2 \
    --header 'Content-Type: application/json' --data-binary @- \
    --config <(printf 'url = "https://api.telegram.org/bot%s/%s"\n' "$token" "$method") \
    2>&1 >&3 3>&- | scrub
} 3>&1 || status=$?
exit "$status"
