#!/usr/bin/env bash
# El destino de correo de cayi-notify: manda por SMTP, con curl, el mensaje que recibe por stdin
# (RFC 5322, ya hecho por el repartidor, sin From ni To) y dice en una línea cómo fue.
#
#   email.sh send < mensaje    # lo manda
#   email.sh check             # solo entra en la cuenta: no manda nada
#   email.sh format            # solo mira que la cuenta esté bien escrita: no conecta (admin.sh)
#
# Sale con 0 si llegó a lanzar curl, y entonces la línea de stdout es
#   smtp=<último código> status=<x.y.z, o -> data=<1 si pidió el mensaje> curl=<salida de curl>
#
# La cuenta se lee solo aquí, de $CREDENTIALS_DIRECTORY/email (LoadCredential= de systemd), cinco
# líneas: server= (host:puerto), user=, password=, from= y to=. Ni la contraseña ni las direcciones
# van en argv, en el entorno ni en un error: a curl le llegan por un --config de una sustitución
# de proceso, que escribe printf (un builtin de bash, sin proceso propio), y de lo que contesta el
# servidor, que suele repetir la dirección, solo salen los códigos. Lo que diga curl se tira: su
# código de salida basta. Nunca -v (enseña el AUTH) ni --write-out con la URL.
set -euo pipefail
export LC_ALL=C # los rangos de abajo, en ASCII

mode=${1:-}
case $mode in
  send | check | format) ;;
  *)
    echo "email.sh: unknown order" >&2
    exit 2
    ;;
esac

fail() { # qué línea de la credencial, sin enseñarla
  echo "email.sh: the email credential: $1" >&2
  exit 2
}
if [[ -z ${CREDENTIALS_DIRECTORY:-} || ! -r $CREDENTIALS_DIRECTORY/email ]]; then
  fail "it is not there (LoadCredential=)"
fi
server='' user='' password='' from='' to=''
while IFS= read -r line || [[ -n $line ]]; do
  value=${line#*=}
  case $line in
    server=*) server=$value ;;
    user=*) user=$value ;;
    password=*) password=$value ;;
    from=*) from=$value ;;
    to=*) to=$value ;;
    *) fail "a line that is not server=, user=, password=, from= or to=" ;;
  esac
done < "$CREDENTIALS_DIRECTORY/email"
# Con estas formas nada puede romper la línea de configuración de curl ni una cabecera. El `:`
# separa el usuario de la contraseña.
address='^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}$'
[[ $server =~ ^([A-Za-z0-9.-]{1,253}):([0-9]{1,5})$ ]] || fail "server= is not host:port"
host=${BASH_REMATCH[1]} port=${BASH_REMATCH[2]}
[[ $user =~ ^[A-Za-z0-9._%+@-]{1,254}$ ]] || fail "user= is not a user name"
[[ $password =~ ^[[:print:]]{1,200}$ ]] || fail "password= is empty or not plain ASCII"
[[ $from =~ $address ]] || fail "from= is not an address"
[[ $to =~ $address ]] || fail "to= is not an address"
if [[ $mode == format ]]; then exit 0; fi
password=${password//\\/\\\\}
password=${password//\"/\\\"}
# El 465 habla TLS desde el principio; en los demás, STARTTLS, y --ssl-reqd lo exige.
scheme=smtp
if ((10#$port == 465)); then scheme=smtps; fi

config() { # la ruta de la URL es el nombre con el que saluda (EHLO), en vez del de la máquina
  printf 'url = "%s://%s:%s/cayi-notify"\nuser = "%s:%s"\n' \
    "$scheme" "$host" "$port" "$user" "$password"
  if [[ $mode == send ]]; then
    printf 'mail-from = "%s"\nmail-rcpt = "%s"\nupload-file = "-"\n' "$from" "$to"
  else
    printf 'request = "NOOP"\n'
  fi
}
message() {
  if [[ $mode == send ]]; then
    printf 'From: %s\r\nTo: %s\r\n' "$from" "$to"
    cat
  fi
}

# De cada línea del servidor (--dump-header las da; nunca lo que manda curl) solo se miran los
# códigos: el básico y, si lo lleva, el ampliado (RFC 3463). El 221 es su adiós, no una respuesta.
codes() {
  local line smtp=0 status=- data=0
  while IFS= read -r -n 1000 line || [[ -n $line ]]; do
    [[ $line =~ ^([0-9]{3})([ -]([245]\.[0-9]{1,3}\.[0-9]{1,3})([^0-9.]|$))? ]] || continue
    if [[ ${BASH_REMATCH[1]} == 221 ]]; then continue; fi
    if [[ ${BASH_REMATCH[1]} == 354 ]]; then data=1; fi
    if [[ -n ${BASH_REMATCH[3]} ]]; then
      status=${BASH_REMATCH[3]}
    elif [[ ${BASH_REMATCH[1]} != "$smtp" ]]; then
      status=-
    fi
    smtp=${BASH_REMATCH[1]}
  done
  printf 'smtp=%s status=%s data=%s ' "$smtp" "$status" "$data"
}

# -q, siempre el primero: curl no lee ningún .curlrc. Sus plazos, por debajo de los 45 s que le da
# el repartidor a este script. Que curl falle no es un error de aquí: su código va en la línea.
set +e
message | curl -q --silent --connect-timeout 10 --max-time 30 --proto '=smtp,smtps' --ssl-reqd \
  --tlsv1.2 --output /dev/null --dump-header - --config <(config) 2> /dev/null | codes
printf 'curl=%s\n' "${PIPESTATUS[1]}"
