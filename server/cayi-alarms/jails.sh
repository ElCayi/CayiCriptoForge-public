# shellcheck shell=bash
# Comprueba desde dentro las jaulas de las unidades de las alarmas, ya instaladas: que lo que se
# les niega se les niega de verdad y que lo que necesitan les llega. systemd ignora en silencio lo
# que no puede aplicar, así que leer la unidad no basta. Se carga con `source`, después de
# checks.sh; lo usan install.sh, tras el ciclo de prueba, y `admin.sh check` (docs/servidor.md,
# "Las jaulas, comprobadas").
#
# Cada unidad se copia con otro nombre en /run (con sus drop-ins; el servicio real no se toca), se
# le cambia solo lo que ejecuta (jail-probe.sh) y se lanza. Ninguna negativa vale sin su control:
# la misma sonda en la misma jaula sin la línea que se mide tiene que poder; en las carpetas de cada
# uno, tiene que poder con lo suyo (ahí la negativa es de los permisos y de la jaula juntos). Si no,
# no se sabe si bloquea la jaula o si falla la sonda: sale NOT CHECKED, y cuenta como fallo.

probe_base=/opt/cayi-alarms
probe_units=/run/systemd/system
probe_state=/var/lib/cayi-alarms
# Una IP de cada red que se niega (IPAddressDeny=). A ninguna le llega más que un byte por UDP al
# puerto 9 (discard), y solo desde la copia sin la lista.
private_ips=(10.255.255.254 172.31.255.254 192.168.255.254)
maybe_no_way=("${private_ips[@]}" 169.254.169.254 100.127.255.254)
denied_ips=(127.0.0.1 "${maybe_no_way[@]}")
# Sockets unix del host: el del journal está en todos; por los otros dos se podría sacar algo.
journal_socket=/run/systemd/journal/stdout
other_sockets=(/run/dbus/system_bus_socket /run/systemd/resolve/io.systemd.Resolve)
io_uring_setup=425 # su número de llamada, el mismo en x86_64 y arm64
outside_ip=192.0.2.1 # de documentación (RFC 5737): no es de nadie
mail_account=/etc/cayi-notify/email # vacío: sin correo
secrets=(/etc/cayi-alarms/healthcheck-url /etc/cayi-notify/healthcheck-url
  /etc/cayi-notify/telegram-token "$mail_account")
ip_lists="IPAddressDeny IPAddressAllow"
# Lo comprobado y lo que falta, de root y legible por ops: lo escribe check_jails y lo lee `status`.
jails_record=$probe_base/jails-checked
retry_wait=30 # s antes de repetir lo de fuera que no contestó, y cuántas veces
retry_times=2

# Escribe la unidad de la sonda a partir de la que llega por la entrada: sin las claves de `quitar`
# ni lo que ejecuta, y con jail-probe.sh en su lugar. Sin la credencial `sin`, si se da: si aún no
# existe, la unidad no arrancaría.
probe_unit_text() { # quitar (claves, con espacios), sin, prueba...
  local drop=$1 without=$2
  shift 2
  awk -v drop="$drop" -v without="$without" '
    BEGIN {
      n = split("Type Restart RestartSec TimeoutStartSec Requires ExecCondition ExecStartPre" \
        " ExecStart ExecStartPost ExecStop ExecStopPost " drop, keys, " ")
      for (i = 1; i <= n; i++) gone[keys[i]] = 1
    }
    dropping { dropping = /\\$/; next }
    /^\[/ { section = $0 }
    section == "[Install]" { next }
    /^[A-Za-z]+[ \t]*=/ {
      key = $0; sub(/[ \t]*=.*/, "", key)
      if (key in gone || (without != "" && index($0, "LoadCredential=" without ":") == 1)) {
        dropping = /\\$/; next
      }
    }
    { print }'
  printf '\n[Service]\nType=oneshot\nTimeoutStartSec=60s\nExecStart=%s/current/jail-probe.sh' \
    "$probe_base"
  printf ' %s' "$@"
  printf '\n'
}

# Lanza la sonda en una copia de `unidad` y deja cada resultado en got["<unidad> <variante>
# <prueba>"]; si no llega al final (el journal tarda, o se cortó), una vez más. Lo que no contestó,
# o lo de una sonda que no llegó al final, queda sin poner: quien juzga lo da por no comprobado.
declare -gA got=()
probe() { # unidad, variante, claves que quitar, prueba...
  probe_once "$@" || {
    echo "the probe in the jail of $1 ($2) did not finish: once more" >&2
    probe_once "$@" || true
  }
}
probe_once() { # lo mismo; sale con 1 si la sonda no llegó al final
  local unit=$1 variant=$2 drop=$3 without='' name lines='' word what result i done=0
  shift 3
  name=cayi-probe-$$-$RANDOM.service
  [[ -s /etc/cayi-notify/telegram-token ]] || without=telegram-token
  if systemctl cat "$unit" | probe_unit_text "$drop" "$without" "$@" > "$probe_units/$name"; then
    systemctl daemon-reload
    systemctl start "$name" > /dev/null 2>&1 || true
    for i in 1 2 3 4 5; do
      journalctl --sync > /dev/null 2>&1 || true
      lines=$(journalctl -u "$name" --no-pager -o cat 2> /dev/null || true)
      if grep -qx 'probe done' <<< "$lines" || ((i == 5)); then break; fi
      sleep 1
    done
  fi
  if grep -qx 'probe done' <<< "$lines"; then
    done=1
    while read -r word what result; do
      if [[ $word == probe && -n $result ]]; then got["$unit $variant $what"]=$result; fi
    done <<< "$lines"
  else
    echo "the probe in the jail of $unit ($variant) did not finish; its journal:" >&2
    tail -n 5 <<< "$lines" >&2
  fi
  rm -f -- "${probe_units:?}/${name:?}"
  systemctl reset-failed "$name" > /dev/null 2>&1 || true
  systemctl daemon-reload
  ((done))
}

# Lo que se va encontrando: `ours`, lo que hay que arreglar o no se pudo comprobar; `outside`, un
# servicio de fuera que tampoco contesta fuera de la jaula ("unidad usuario host dns|host", con el
# host del correo como `smtp:<host>:<puerto>`);
# `pending`, lo que aún no existe y no se pudo mirar.
ours=0 outside=() pending=()
bad() { ours=$((ours + 1)); echo "FAIL: $*" >&2; }
unknown() { ours=$((ours + 1)); echo "NOT CHECKED: $*" >&2; }
down() { # unidad, usuario, host, qué falla (dns o host), texto...
  outside+=("$1 $2 $3 $4")
  shift 4
  echo "FAIL (outside): $*. Not our block" >&2
}
# Sin Hyperliquid no hay velas, y sin DNS nada: eso no se deja para luego. Telegram, Healthchecks y
# el correo, sí.
outside_required() {
  local item
  for item in "${outside[@]}"; do
    if [[ $item == *" dns" || $item == *" api.hyperliquid.xyz "* ]]; then return 0; fi
  done
  return 1
}

# Las negativas de red, sockets y llamadas: en esa variante no puede (`esperado`), y sin lo que la
# bloquea, sí (`puede`).
#
# Una red a la que este servidor no tiene camino (una ruta `blackhole` o `prohibit` del proveedor)
# no la alcanza ni el control: no dice nada de la jaula, así que no cuenta como buena, pero tampoco
# como fallo (si el control sí la alcanza, camino hay, y lo que diga la jaula no se entiende); que al
# menos una red privada quede probada lo exige check_online. El propio servidor (127.0.0.1, ::1) sí
# tiene que alcanzarlo el control.
refuses() { # unidad, variante, esperado, puede, qué lo bloquea, prueba...
  local unit=$1 variant=$2 wanted=$3 can=$4 by=$5 what name jail control ok=() no_way=()
  shift 5
  for what; do
    name=${what#*:}
    if [[ $what == syscall:* ]]; then name="system call $name"; fi
    jail=${got["$unit $variant $what"]:-nothing}
    control=${got["$unit open $what"]:-nothing}
    if [[ $jail == "$can" ]]; then
      bad "$unit REACHES $name: $by does not block it"
    elif [[ $jail == "$wanted" && $control == "$can" ]]; then
      ok+=("$name")
    elif [[ " ${maybe_no_way[*]} " == *" $name "* && $jail != nothing && $control != nothing \
      && $control != "$can" ]]; then
      no_way+=("$name ($control)")
    else
      unknown "$unit and $name: with $by the probe says '$jail' (expected $wanted), and without" \
        "it, '$control' (expected $can)"
    fi
  done
  if ((${#ok[@]})); then echo "ok: $unit does not reach ${ok[*]}: $by; without it, it does"; fi
  if ((${#no_way[@]})); then
    echo "not measured: this server has no way to ${no_way[*]}, with or without the jail of $unit"
  fi
  refused_now=("${ok[@]}")
}

# La prueba de un destino: por HTTPS, o por SMTP si lo dice.
probe_of() { if [[ $1 == smtp:* ]]; then echo "$1"; else echo "https:$1"; fi; }

# El servidor de correo como destino, `smtp:<host>:<puerto>`, si hay cuenta; nada si no. De la cuenta
# solo se lee esa línea, que no es secreta.
mail_target() {
  local server
  [[ -s $mail_account ]] || return 0
  server=$(sed -n 's/^server=//p' "$mail_account")
  if [[ $server =~ ^[A-Za-z0-9.-]{1,253}:[0-9]{1,5}$ ]]; then
    echo "smtp:$server"
  else
    echo "smtp:unreadable" # la sonda no llegará: no se da por comprobado
  fi
}

# Lo que sí debe alcanzar. Si no llega, se busca quién lo corta, en el mismo intento: la misma jaula
# sin la lista de IPs, y su usuario sin jaula ninguna, al mismo sitio. Solo si tampoco llega así es
# de fuera, y entonces basta con repetir.
reaches() { # unidad, usuario, host...
  local unit=$1 user=$2 host what jail open plain why
  shift 2
  for host; do
    what=$(probe_of "$host")
    jail=${got["$unit jail $what"]:-nothing}
    if [[ $jail == reached ]]; then
      echo "ok: $unit reaches $host"
      continue
    fi
    unset 'got["$unit open $what"]'
    probe "$unit" open "$ip_lists" "$what"
    open=${got["$unit open $what"]:-nothing}
    plain=$(as_user "$user" "$probe_base/current/jail-probe.sh" "$what" 2> /dev/null \
      | sed -n 's/^probe [^ ]* //p' || true)
    # Otra vez dentro: que un corte de un momento no parezca un bloqueo.
    unset 'got["$unit jail $what"]'
    probe "$unit" jail "" "$what"
    jail=${got["$unit jail $what"]:-nothing}
    if [[ $jail == reached ]]; then
      echo "ok: $unit reaches $host (at the second try)"
    elif [[ $jail == nothing ]]; then
      unknown "$unit and $host: the probe did not answer from its jail"
    elif [[ $jail == no-dns && ($open == reached || $plain == no-answer*) ]]; then
      # También con el servicio caído: fuera de la jaula su nombre sí se resuelve.
      bad "$unit cannot resolve $host: OUR BLOCK. IPAddressAllow= lacks this server's DNS" \
        "(/etc/resolv.conf). Repeating will not help"
    elif [[ $open == reached ]]; then
      bad "$unit does not reach $host ($jail): OUR BLOCK, its IPAddressDeny= list; without it," \
        "it does. Repeating will not help"
    elif [[ $plain == reached ]]; then
      bad "$unit does not reach $host ($jail): OUR BLOCK, something else in its jail; the same" \
        "user outside it does. Repeating will not help"
    elif [[ $plain == no-dns && $host == smtp:* ]]; then
      # Este nombre lo teclea Cayi: puede ser una errata, y no dice nada del DNS del servidor.
      down "$unit" "$user" "$host" host "nothing here resolves the mail server $host: is it well" \
        "written? (deploy-alarms.sh email-credentials)"
    elif [[ $plain == no-dns ]]; then
      why="nothing here resolves $host, not even without any jail:"
      down "$unit" "$user" "$host" dns "$why this server's DNS or its network is down"
    elif [[ $plain == no-answer* ]]; then
      why="$host does not answer, not even without any jail ($plain):"
      down "$unit" "$user" "$host" host "$why the service or this server's network is down"
    else
      unknown "$unit and $host: '$jail' in its jail, and the control without a jail did not answer"
    fi
  done
}

# Repite solo lo de fuera que no contestó, tras esperar.
retry_outside() { # segundos, veces
  local i
  for ((i = 0; i < $2 && ${#outside[@]}; i++)); do
    echo "something outside does not answer: only that, again in $1 s"
    sleep "$1"
    probe_outside
  done
}
probe_outside() { # lo que hay en `outside`, una vez
  local again=("${outside[@]}") item unit user host
  outside=()
  for item in "${again[@]}"; do
    read -r unit user host _ <<< "$item"
    unset 'got["$unit jail $(probe_of "$host")"]'
    probe "$unit" jail "" "$(probe_of "$host")"
    reaches "$unit" "$user" "$host"
  done
}

# Lo que no debe leer, con dos controles: que la sonda lee lo suyo y que el archivo está. Uno que
# aún no existe (el token, antes de ponerlo) no se da por bueno: se dice al final que falta, y se
# mira al ponerlo (admin.sh, restart_notify).
reads_only() { # unidad, lo suyo, ruta que no...
  local unit=$1 own=$2 path jail ok=()
  shift 2
  jail=${got["$unit jail read:$own"]:-nothing}
  if [[ $jail != read ]]; then
    unknown "$unit cannot read $own ('$jail'), which it needs: what it is refused proves nothing"
    return
  fi
  for path; do
    jail=${got["$unit jail read:$path"]:-nothing}
    if [[ $jail == read ]]; then
      bad "$unit READS $path"
    elif [[ ! -e $path ]]; then # todas, en carpetas de root: mirar si están no sigue nada ajeno
      [[ " ${pending[*]} " == *" $path "* ]] || pending+=("$path")
    elif [[ $jail == refused ]]; then
      ok+=("$path")
    else
      unknown "$unit and $path: it is there, and the probe says '$jail' (expected refused)"
    fi
  done
  if ((${#ok[@]})); then echo "ok: $unit reads $own, and not ${ok[*]}"; fi
}

writes_only() { # unidad, lo suyo, carpeta que no...
  local unit=$1 own=$2 path jail ok=()
  shift 2
  jail=${got["$unit jail write:$own"]:-nothing}
  if [[ $jail != wrote ]]; then
    unknown "$unit cannot write in $own ('$jail'), which it needs: what it is refused proves" \
      "nothing"
    return
  fi
  for path; do
    jail=${got["$unit jail write:$path"]:-nothing}
    if [[ $jail == wrote ]]; then
      bad "$unit WRITES in $path"
    elif [[ $jail == refused || $jail == read-only ]]; then
      ok+=("$path")
    else
      unknown "$unit and writing in $path: the probe says '$jail' (expected refused)"
    fi
  done
  if ((${#ok[@]})); then echo "ok: $unit writes in $own, and not in ${ok[*]}"; fi
}

# Lo que solo puede venir de la jaula. Una carpeta donde escribe cualquiera ($open_dir, 1777):
# dentro es de solo lectura (ProtectSystem=) y, en la copia sin esa línea, se escribe. Y lo que el
# núcleo le aplica al proceso, leído de /proc.
jail_itself() { # unidad
  local unit=$1 status wanted=nnp=1,capbnd=0,seccomp=2
  refuses "$unit" jail read-only wrote "its ProtectSystem=" "write:$open_dir"
  status=${got["$unit jail status:self"]:-nothing}
  if [[ $status == "$wanted" ]]; then
    echo "ok: $unit has no new privileges, no capabilities and a system call filter"
  elif [[ $status == nnp=[01],capbnd=*,seccomp=[012] ]]; then
    bad "$unit runs with $status, not $wanted: systemd did not apply part of its jail"
  else
    unknown "$unit: the probe says '$status' of its privileges (expected $wanted)"
  fi
}

# Las dos con red: la lista de IPs, sus servicios y lo suyo.
check_online() { # unidad, usuario, lo que lee, lo que escribe, "hosts", "lo que no", "ni escribe",
  # y "lo que su grupo le dejaría leer y su jaula no"
  local unit=$1 user=$2 reads=$3 writes=$4 hosts no_read no_write ips=("${denied_ips[@]}")
  local ip host targets=() private=0 hidden
  read -r -a hidden <<< "${8:-}"
  read -r -a hosts <<< "$5"
  read -r -a no_read <<< "$6"
  read -r -a no_write <<< "$7"
  # ::1 solo si este servidor lo tiene: sin él no hay nada que alcanzar.
  if grep -q '^0\{31\}1 ' /proc/net/if_inet6 2> /dev/null; then ips+=(::1); fi
  probe "$unit" jail "" "${ips[@]/#/udp:}" "read:$reads" "${no_read[@]/#/read:}" \
    "write:$writes" "${no_write[@]/#/write:}" "write:$open_dir" status:self \
    write:/dev/shm "${hidden[@]/#/read:}"
  probe "$unit" open "$ip_lists ProtectSystem InaccessiblePaths" "${ips[@]/#/udp:}" \
    "write:$open_dir" write:/dev/shm "${hidden[@]/#/read:}"
  jail_itself "$unit"
  refuses "$unit" jail refused wrote "its InaccessiblePaths=" write:/dev/shm
  refuses "$unit" jail refused read "its InaccessiblePaths=" "${hidden[@]/#/read:}"
  for host in "${hosts[@]}"; do targets+=("$(probe_of "$host")"); done
  probe "$unit" jail "" "${targets[@]}"
  refuses "$unit" jail blocked sent "its IPAddressDeny= list" "${ips[@]/#/udp:}"
  for ip in "${private_ips[@]}"; do
    if [[ " ${refused_now[*]} " == *" $ip "* ]]; then private=$((private + 1)); fi
  done
  ((private)) || unknown "$unit and the private networks: none of ${private_ips[*]} could be measured"
  reaches "$unit" "$user" "${hosts[@]}"
  reads_only "$unit" "$reads" "${no_read[@]}"
  writes_only "$unit" "$writes" "${no_write[@]}"
}

# Las dos sin red: no hay ni un socket, tampoco unix (RestrictAddressFamilies=); con uno, ninguna
# salida (PrivateNetwork=) ni los del host que resuelven nombres (InaccessiblePaths=): cada capa,
# por separado. Y sin io_uring, que se salta la primera. El control, sin ninguna de ellas.
check_offline() { # unidad, lo que lee, lo que escribe, "lo que no", "ni escribe"
  local unit=$1 reads=$2 writes=$3 no_read no_write link path others=()
  local call=syscall:$io_uring_setup
  local offline_keys="RestrictAddressFamilies PrivateNetwork InaccessiblePaths"
  offline_keys+=" SystemCallFilter ProtectSystem"
  read -r -a no_read <<< "$4"
  read -r -a no_write <<< "$5"
  link=link:$probe_state/live/tmp:$probe_state/outbox/alarms
  # De los que resuelven nombres, los que tenga este servidor.
  for path in "${other_sockets[@]}"; do
    if [[ -S $path ]]; then others+=("unix:$path"); fi
  done
  probe "$unit" jail "" "udp:$outside_ip" "unix:$journal_socket" "${others[@]}" "$call" \
    "read:$reads" "${no_read[@]/#/read:}" "write:$writes" "${no_write[@]/#/write:}" "$link" \
    "write:$open_dir" status:self
  probe "$unit" netns "$ip_lists RestrictAddressFamilies" "udp:$outside_ip" "${others[@]}"
  probe "$unit" open "$ip_lists $offline_keys" "udp:$outside_ip" "unix:$journal_socket" "${others[@]}" \
    "$call" "write:$open_dir"
  jail_itself "$unit"
  refuses "$unit" jail no-socket sent "its network jail" "udp:$outside_ip"
  refuses "$unit" netns unreachable sent "PrivateNetwork= alone" "udp:$outside_ip"
  refuses "$unit" jail no-socket connected "RestrictAddressFamilies=none" "unix:$journal_socket" \
    "${others[@]}"
  refuses "$unit" netns refused connected "InaccessiblePaths= alone" "${others[@]}"
  refuses "$unit" jail killed allowed "its SystemCallFilter=" "$call"
  reads_only "$unit" "$reads" "${no_read[@]}"
  writes_only "$unit" "$writes" "${no_write[@]}"
  # El enlace de cada aviso: con dos montajes de escritura daría EXDEV y no saldría ninguno.
  case ${got["$unit jail $link"]:-nothing} in
    linked) echo "ok: $unit links from live/tmp/ to outbox/alarms/" ;;
    exdev) bad "$unit cannot link from live/tmp/ to outbox/alarms/ (two mounts): no alert goes out" ;;
    *) unknown "$unit: the link to outbox/alarms/ says '${got["$unit jail $link"]:-nothing}'" ;;
  esac
}

# ops, que entra a mirar sin root: lee lo del vivo y nada más. No es una jaula, son permisos.
check_ops() {
  local s=$probe_state path ok=()
  if ! id -u ops > /dev/null 2>&1; then
    pending+=(user:ops)
    return
  fi
  for path in "$s/live" "$s/seen" "$s/outbox/alarms"; do
    can_read ops "$path" || { unknown "ops cannot read $path, which it needs"; return; }
  done
  for path in "${secrets[@]}" /etc/cayi-notify/routes.json "$s/state"; do
    if can_read ops "$path"; then
      bad "ops READS $path"
    elif [[ -e $path ]]; then
      ok+=("$path")
    fi
  done
  echo "ok: ops reads live/, seen/ and outbox/alarms/, and not ${ok[*]}"
}

# Apunta en $jails_record qué versión se comprobó y qué falta, para `status`. El commit va dentro:
# con otro instalado, lo de antes no vale.
write_record() {
  local result=ok item
  if ((ours)); then result=fail; fi
  rm -f -- "$jails_record" # si no se puede escribir, mejor ninguno que el de antes
  {
    printf 'commit %s\nat %s\nresult %s\n' "$(readlink "$probe_base/current")" "$(date +%s)" "$result"
    for item in "${outside[@]}"; do printf 'outside %s\n' "$item"; done
    for item in "${pending[@]}"; do printf 'missing %s\n' "$item"; done
  } > "$jails_record.new" && chmod 0644 "$jails_record.new" \
    && mv -T -- "$jails_record.new" "$jails_record" \
    || echo "WARNING: cannot write $jails_record: status will say nothing is checked" >&2
}
# Lee el apunte en `checked_result` (none si no hay o es de otra versión), `checked_at`, `outside` y
# `pending`.
read_record() {
  local key value commit=''
  checked_result=none checked_at=0 outside=() pending=()
  [[ -r $jails_record ]] || return 0
  while read -r key value; do
    case $key in
      commit) commit=$value ;;
      at) if [[ $value =~ ^[0-9]{1,12}$ ]]; then checked_at=$value; fi ;;
      result) checked_result=$value ;;
      outside) outside+=("$value") ;;
      missing) pending+=("$value") ;;
    esac
  done < "$jails_record"
  if [[ $commit != "$(readlink "$probe_base/current")" ]]; then
    checked_result=none outside=() pending=()
  fi
}

# Dice qué parte de las jaulas sigue sin comprobar, según el apunte. Sale con 0 solo si se comprobó
# todo, bien y en la versión instalada; si no, con 3.
jails_report() {
  local item unit host said=0
  read_record
  case $checked_result in
    ok) ;;
    fail)
      echo "jails: NOT RIGHT: something of ours failed in their last check, or could not be checked"
      said=1
      ;;
    *)
      echo "jails: NOT CHECKED YET: there is no check of the version installed ($jails_record)"
      said=1
      ;;
  esac
  for item in "${outside[@]}"; do
    read -r unit _ host _ <<< "$item"
    echo "jails: NOT CHECKED YET: that $unit reaches $host (it did not answer, not even without" \
      "the jail)"
    said=1
  done
  for item in "${pending[@]}"; do
    if [[ $item == user:ops ]]; then
      echo "jails: NOT CHECKED YET: what the user ops reads (there was no such user)"
    else
      echo "jails: NOT CHECKED YET: who reads $item (it was not there)"
    fi
    said=1
  done
  if ((!said)); then
    echo "ok: jails: all checked, $(date -d "@$checked_at" '+%F %T')"
    return 0
  fi
  if [[ $EUID -ne 0 ]]; then echo "only root can test the jails: deploy-alarms.sh check"; fi
  return 3
}

# Vuelve a probar lo que faltaba (`status` como root), sin esperas: solo lo de fuera, si es solo
# eso; todo, si no hay un apunte bueno de esta versión o si ya está algo que no estaba.
recheck_jails() {
  local item full=0
  read_record
  [[ $checked_result == ok ]] || full=1
  for item in "${pending[@]}"; do
    if [[ $item == user:ops ]]; then
      if id -u ops > /dev/null 2>&1; then full=1; fi
    elif [[ -e $item ]]; then
      full=1
    fi
  done
  if ((full)); then
    retry_times=0
    check_jails || true
  elif ((${#outside[@]})); then
    got=() ours=0
    probe_outside
    write_record
  fi
}

# Todo. Sale con 0 si lo que hay está comprobado y bien; con 1 si algo nuestro falla o no se pudo
# comprobar; con 2 si no contesta Hyperliquid o el DNS, y con 3 si solo falta Telegram,
# Healthchecks o el correo (tampoco contestan sin la jaula). Lo que falte queda en $jails_record.
check_jails() {
  local s=$probe_state routes=/etc/cayi-notify/routes.json unit
  local private="${secrets[*]} /root" roots="$s $s/outbox /etc /opt/cayi-alarms /var/lib"
  got=() ours=0 outside=() pending=()
  open_dir=$(mktemp -d /run/cayi-jail.XXXXXX)
  chmod 1777 "$open_dir"
  check_online cayi-alarms-fetch.service cayi-alarms-fetch "$s/live" "$s/seen" \
    "api.hyperliquid.xyz hc-ping.com" "$private $routes $s/state" \
    "$s/live $s/outbox/alarms $s/state $roots"
  check_online cayi-notify.service cayi-notify "$s/outbox/alarms" "$s/state" \
    "api.telegram.org hc-ping.com $(mail_target)" "$private" "$s/live $s/outbox/alarms $s/seen $roots" \
    "$s/live $s/seen"
  for unit in cayi-alarms.service cayi-alarms-prune.service; do
    check_offline "$unit" "$s/seen" "$s/live" "$private $routes $s/state" \
      "$s/seen $s/state $roots"
  done
  check_ops
  rm -rf -- "$open_dir"
  retry_outside "$retry_wait" "$retry_times"
  write_record
  if ((${#pending[@]})); then
    echo "NOT CHECKED YET, it is not there: ${pending[*]} (deploy-alarms.sh check, when it is)"
  fi
  if ((ours)); then
    echo "jails: $ours checks fail or could not be done (above): not a matter of repeating" >&2
    return 1
  elif outside_required; then
    echo "jails: nothing of ours fails, but Hyperliquid or the DNS does not answer (above):" \
      "repeat later" >&2
    return 2
  elif ((${#outside[@]})); then
    echo "WARNING: jails: nothing of ours fails, but something outside does not answer, so its way" \
      "out is NOT CHECKED (above): deploy-alarms.sh check, later" >&2
    return 3
  fi
  echo "ok: the jails, checked from inside, each refusal with its control: the network, the host's" \
    "sockets and writing outside their folders; and no privileges. Who reads what is file" \
    "permissions and jail together. Not looked at: the rest of each unit (PrivateTmp=," \
    "PrivateDevices=, PrivateUsers=, ProtectKernel*=...)"
}
