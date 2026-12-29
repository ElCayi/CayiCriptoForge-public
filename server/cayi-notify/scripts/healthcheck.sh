#!/usr/bin/env bash
# El ping de cayi-notify a Healthchecks.io: lo llama el repartidor, como mucho una vez por minuto
# y solo cuando Telegram le ha aceptado algo. Mide "vivo y Telegram le acepta", nunca "Cayi
# confirmó".
#
# La URL del check se lee solo aquí, de $CREDENTIALS_DIRECTORY/healthcheck-url (LoadCredential=),
# como el token: quien la tiene puede fingir que todo va bien. Nunca va en argv, en el entorno ni
# en un error.
set -euo pipefail

if [[ -z ${CREDENTIALS_DIRECTORY:-} || ! -r $CREDENTIALS_DIRECTORY/healthcheck-url ]]; then
  echo "healthcheck.sh: no healthcheck-url credential (LoadCredential=)" >&2
  exit 2
fi
url=$(< "$CREDENTIALS_DIRECTORY/healthcheck-url")
url=${url%$'\n'}
# Solo https y nada que pueda romper la línea de configuración de curl.
if [[ ! $url =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?/[A-Za-z0-9/_.-]+$ ]]; then
  echo "healthcheck.sh: the healthcheck-url credential is not an https URL" >&2
  exit 2
fi

# La parte secreta es la ruta (el uuid del check); el host no lo es.
secret=${url#https://*/}
scrub() {
  local line
  while IFS= read -r line || [[ -n $line ]]; do
    line=${line//"$url"/"<url>"}
    line=${line//"$secret"/"<check>"}
    printf 'healthcheck.sh: %s\n' "${line:0:300}" >&2
  done
}

# -q, siempre el primero: curl no lee ningún .curlrc, cuyo `proxy` o `trace-ascii` no pasaría
# por el filtro.
status=0
{
  curl -q --silent --show-error --fail --max-time 10 --proto '=https' --tlsv1.2 \
    --output /dev/null --config <(printf 'url = "%s"\n' "$url") 2>&1 >&3 3>&- < /dev/null | scrub
} 3>&1 || status=$?
exit "$status"
