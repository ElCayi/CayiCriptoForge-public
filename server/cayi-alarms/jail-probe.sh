#!/usr/bin/env bash
# Prueba desde dentro lo que deja hacer la jaula de una unidad de las alarmas. Lo lanza jails.sh en
# una copia de la unidad real, con su usuario, y es él quien juzga: aquí solo se intenta cada cosa
# y se dice qué pasó, en una línea `probe <prueba> <resultado>`. La última, `probe done`: sin ella,
# la sonda no llegó al final.
#
#   jail-probe.sh udp:<ip>        # manda un byte: sent, blocked (EPERM), unreachable, no-socket
#   jail-probe.sh unix:<ruta>     # se conecta a un socket del host: connected, no-socket, refused
#   jail-probe.sh syscall:<n>     # la llama con basura: killed (SIGSYS) o allowed
#   jail-probe.sh https:<host>    # habla con él, sin credenciales: reached, no-dns, no-answer
#   jail-probe.sh smtp:<host>:<puerto>  # lo mismo con un servidor de correo, por TLS
#   jail-probe.sh read:<ruta>     # lee un byte, o lista la carpeta: read, refused, missing
#   jail-probe.sh write:<carpeta> # crea un archivo y lo borra: wrote, refused, read-only, missing
#   jail-probe.sh status:self     # lo que el núcleo le aplica: nnp=1,capbnd=0,seccomp=2
#   jail-probe.sh link:<de>:<a>   # crea en una y enlaza en la otra: linked, exdev, refused
#
# Lo que no encaja en ninguno sale como `other`. UDP, y no TCP, porque IPAddressDeny= tira el
# paquete al salir: con UDP el núcleo contesta EPERM en el acto; con TCP solo se ve un plazo
# agotado, que no distingue un bloqueo de un puerto callado. El filtro mira la IP, no el protocolo.
set -uo pipefail
export LC_ALL=C # los errores del sistema, en inglés: se leen abajo

result() { # texto de un error -> resultado
  case $1 in
    *"Operation not permitted"*) echo blocked ;;
    *"Address family not supported"*) echo no-socket ;;
    *"unreachable"* | *"Cannot assign requested address"*) echo unreachable ;;
    *"Permission denied"*) echo refused ;;
    *"Read-only file system"*) echo read-only ;; # esto solo lo dice la jaula, no los permisos
    *"No such file or directory"*) echo missing ;;
    *"cross-device link"*) echo exdev ;;
    *) echo other ;;
  esac
}
udp() {
  local why
  if why=$( (exec 3<> "/dev/udp/$1/9" && printf x >&3) 2>&1); then echo sent; else result "$why"; fi
}
unix() {
  local why
  if why=$(python3 -I -c '
import socket, sys
try:
    socket.socket(socket.AF_UNIX, socket.SOCK_STREAM).connect(sys.argv[1])
except OSError as exc:
    sys.exit(exc.strerror)' "$1" 2>&1); then echo connected; else result "$why"; fi
}
syscall() { # número; con argumentos que el núcleo rechaza: solo se mira si llega a él
  local code=0
  (python3 -I -c '
import ctypes, sys
ctypes.CDLL(None).syscall(int(sys.argv[1]), 0, None)' "$1") > /dev/null 2>&1 || code=$?
  case $code in
    0) echo allowed ;;
    159) echo killed ;; # 128 + SIGSYS
    *) echo other ;;
  esac
}
status() { # sin privilegios nuevos, sin capacidades, con filtro de llamadas
  awk '$1 == "NoNewPrivs:" { n = $2 } $1 == "Seccomp:" { s = $2 }
    $1 == "CapBnd:" { c = $2; sub(/^0+/, "", c); if (c == "") c = 0 }
    END { print "nnp=" n ",capbnd=" c ",seccomp=" s }' /proc/self/status
}
https() {
  local code=0
  timeout 8 getent ahosts "$1" > /dev/null 2>&1 || { echo no-dns; return; }
  # Cualquier respuesta HTTP vale: se prueba el camino, no el servicio.
  curl -q --silent --output /dev/null --max-time 10 --connect-timeout 6 --proto '=https' \
    --tlsv1.2 "https://$1/" 2> /dev/null < /dev/null || code=$?
  if ((code == 0)); then echo reached; else echo "no-answer(curl:$code)"; fi
}
smtp() { # host:puerto
  local code=0 said scheme=smtp
  timeout 8 getent ahosts "${1%:*}" > /dev/null 2>&1 || { echo no-dns; return; }
  if [[ ${1##*:} == 465 ]]; then scheme=smtps; fi
  # Cualquier código SMTP vale, también un "no" por no entrar; pero con TLS (64: no lo ofrece).
  said=$(curl -q --silent --output /dev/null --max-time 10 --connect-timeout 6 \
    --proto '=smtp,smtps' --ssl-reqd --tlsv1.2 --write-out '%{response_code}' \
    "$scheme://$1/cayi-notify" 2> /dev/null < /dev/null) || code=$?
  if ((code == 0)) || [[ $code != 64 && $said == [1-5][0-9][0-9] ]]; then
    echo reached
  else
    echo "no-answer(curl:$code)"
  fi
}
read_one() {
  local why
  if [[ -d $1 ]]; then
    why=$(ls -A -- "$1" 2>&1 > /dev/null) && { echo read; return; }
  else
    why=$(head -c 1 -- "$1" 2>&1 > /dev/null) && { echo read; return; }
  fi
  result "$why"
}
write_one() {
  local file
  if file=$(mktemp -- "$1/.jail-probe.XXXXXX" 2>&1); then
    unlink "$file"
    echo wrote
  else
    result "$file"
  fi
}
link_one() { # de, a
  local file why
  mkdir -p -- "$1" 2> /dev/null
  file=$(mktemp -- "$1/.jail-probe.XXXXXX" 2>&1) || { result "$file"; return; }
  if why=$(ln -- "$file" "$2/${file##*/}" 2>&1); then
    unlink "$2/${file##*/}"
    echo linked
  else
    result "$why"
  fi
  unlink "$file"
}

for what; do
  value=${what#*:}
  case $what in
    udp:*) got=$(udp "$value") ;;
    unix:*) got=$(unix "$value") ;;
    syscall:*) got=$(syscall "$value") ;;
    https:*) got=$(https "$value") ;;
    smtp:*) got=$(smtp "$value") ;;
    read:*) got=$(read_one "$value") ;;
    write:*) got=$(write_one "$value") ;;
    status:*) got=$(status) ;;
    link:*) got=$(link_one "${value%%:*}" "${value#*:}") ;;
    *) got=other ;;
  esac
  printf 'probe %s %s\n' "$what" "$got"
done
echo "probe done"
