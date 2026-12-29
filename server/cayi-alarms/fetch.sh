#!/usr/bin/env bash
# Pide a la API pública de Hyperliquid las velas que necesita el vivo de las alarmas y deja cada
# respuesta tal cual, comprimida, en seen/ (docs/servidor.md, "Las alarmas"). Es la única pieza
# de las alarmas con red: la lanza cayi-alarms-fetch.service justo antes de cada ciclo del vivo
# (cayi-alarms.service), que corre sin red y solo lee lo que deja aquí.
#
#   fetch.sh [STATE]        # STATE: /var/lib/cayi-alarms
#
# Qué pedir lo dice el vivo en live/want/<instrumento>-<barra> (el startTime en ms), y se trata como
# entrada no fiable: solo los pares de abajo, solo un entero en un rango posible; si no vale, la
# ventana entera. Un par sin want/ no se pide: no lo vigila ninguna alarma. Cada respuesta va a
# seen/<instrumento>/<barra>/<AAAAMMDD>/<fin>.json.gz (<fin>, el endTime pedido, en UTC), la forma
# que lee cayiforge.alarms.live, escrita en un temporal y enlazada con link(), que falla si ya
# existe: nunca sobrescribe.
#
# Cada par se pide cada minuto hasta tener la vela recién cerrada, es decir, una respuesta que
# traiga la vela siguiente (el vivo da una vela por cerrada solo así): en 1m, cada minuto; en 15m
# y 4h, al cerrar la suya y, si aún no llegó la siguiente, también los minutos que sigan.
#
# Tras una caída larga (want/ antes de lo que cabe en una respuesta), una segunda petición que
# acaba donde empieza la primera: la API guarda unos 228 min más en 1m (docs/datos.md).
#
# Además, el ping de Healthchecks del vivo, que no tiene red: el del ciclo anterior, que dejó
# record-cycle.sh en live/last-cycle. Uno bueno si acabó bien y es reciente; si no, nada, y /fail (con
# el motivo) solo a las 5 pasadas malas seguidas: un minuto sin velas no pone el check en rojo.
# Uno por pasada como mucho. La URL es la credencial healthcheck-url de la unidad
# (LoadCredential=), como en server/cayi-notify/scripts/healthcheck.sh: nunca va en argv, en el
# entorno ni en un error. Vacía, no hay ping.
#
# Sale con 0 aunque alguna petición falle (lo dice el journal y el vivo, sin velas nuevas, se
# declara ciego); con 2 si no puede escribir en seen/.
set -euo pipefail
umask 027

state=${1:-/var/lib/cayi-alarms}
seen=$state/seen
work=$seen/.fetch # lo suyo: los temporales y qué vela tiene ya cada par
api=https://api.hyperliquid.xyz/info
instrument=BTC-USD-PERP.HYPERLIQUID # el único que puede vigilar el vivo (live.PRECISIONS)
coin=BTC
# El paso de cada barra, en ms: las de cayiforge.data.bars.INTERVALS (un test lo compara).
declare -A step_ms=([1m]=60000 [5m]=300000 [15m]=900000 [30m]=1800000 [1h]=3600000
  [4h]=14400000 [1d]=86400000)
api_rows=5000      # las velas que da una respuesta, la abierta incluida (recorded.API_ROWS)
keep_days=90       # como live.KEEP_DAYS: lo de más se poda
deadline_s=30      # pasado esto no se empieza otro par: el vivo tiene que caber en el minuto
max_skew_s=60      # el reloj frente al Date de la API, como el grabador
stale_s=150        # un last-cycle más viejo: el vivo no corrió (se tolera un ciclo perdido)
bad_cycles=5       # las pasadas malas seguidas que hacen falta para un /fail
max_bytes=8000000  # una respuesta mayor no es de velas (la ventana entera de 1m, ~700 kB)

log() { printf 'fetch: %s\n' "$*" >&2; }

# Lee un archivo corto del vivo (want/, last-cycle) sin seguir un symlink ni leer de más. Su
# contenido nunca se enseña: un symlink cambiado a la credencial no debe acabar en el journal.
read_small() { # archivo, [bytes: 64]
  [[ -f $1 && ! -L $1 ]] || return 1
  head -c "${2:-64}" -- "$1"
}

started=$SECONDS
if ! mkdir -p "$work/tmp" || [[ ! -w $seen ]]; then
  log "cannot write in $seen"
  exit 2
fi
# Lo que dejó una pasada que murió.
find "$work/tmp" -mindepth 1 -maxdepth 1 -type f -mmin +60 -delete

# --- Healthchecks: el resultado del ciclo anterior del vivo -----------------------------------

ping_health() { # sufijo ("" o "/fail"), cuerpo
  local url secret status=0
  url=$(< "$CREDENTIALS_DIRECTORY/healthcheck-url")
  url=${url%$'\n'}
  # Solo https y nada que pueda romper la línea de configuración de curl.
  if [[ ! $url =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?/[A-Za-z0-9/_.-]+$ ]]; then
    log "the healthcheck-url credential is not an https URL; no ping"
    return 0
  fi
  # La parte secreta es la ruta (el uuid del check); el host no lo es.
  secret=${url#https://*/}
  scrub() {
    local line
    while IFS= read -r line || [[ -n $line ]]; do
      line=${line//"$url"/"<url>"}
      line=${line//"$secret"/"<check>"}
      log "healthcheck: ${line:0:300}"
    done
  }
  # -q, siempre el primero: curl no lee ningún .curlrc.
  {
    curl -q --silent --show-error --fail --max-time 10 --proto '=https' --tlsv1.2 \
      --output /dev/null --data-raw "$2" --config <(printf 'url = "%s%s"\n' "$url" "$1") \
      2>&1 >&3 3>&- < /dev/null | scrub
  } 3>&1 || status=$?
  if ((status)); then log "healthcheck: ping failed (curl $status)"; fi
}

health() {
  local line now_s age result code status bad=0 why
  if [[ -z ${CREDENTIALS_DIRECTORY:-} || ! -s $CREDENTIALS_DIRECTORY/healthcheck-url ]]; then
    return 0 # sin URL: no hay ping
  fi
  # Sin last-cycle el vivo no ha corrido nunca: nada que decir aún.
  line=$(read_small "$state/live/last-cycle" 128) || return 0
  now_s=$(date +%s)
  if [[ $line =~ ^([0-9]{1,12})\ ([a-z-]{1,32})\ ([a-z-]{1,16})\ ([A-Za-z0-9-]{1,16})( [0-9]{1,15}){0,3}$ ]]; then
    age=$((now_s - 10#${BASH_REMATCH[1]}))
    result=${BASH_REMATCH[2]} code=${BASH_REMATCH[3]} status=${BASH_REMATCH[4]}
    why="last live cycle: $result, $code $status, $age s ago"
    if [[ $result == success ]] && ((age >= 0 && age <= stale_s)); then
      rm -f -- "$work/bad-cycles"
      ping_health "" "$why"
      return 0
    fi
  else
    why="last-cycle is not readable"
  fi
  # Un ciclo malo suelto (un minuto sin velas) no se dice: el grupo que suena no debe parpadear
  # de noche (Tg-2). Sin ping, Healthchecks avisa solo pasados su periodo y su margen; /fail, con
  # el motivo, a los `bad_cycles` seguidos.
  if bad=$(read_small "$work/bad-cycles") && [[ $bad =~ ^[0-9]{1,6}$ ]]; then
    bad=$((10#$bad))
  else
    bad=0
  fi
  bad=$((bad + 1))
  if ! { printf '%s\n' "$bad" > "$work/bad-cycles.new" \
    && mv -f -- "$work/bad-cycles.new" "$work/bad-cycles"; } 2> /dev/null; then
    # Con el disco lleno la cuenta no sube y nunca llegaría el /fail: al menos, el journal.
    log "healthcheck: cannot write the count of bad passes (the disk full?): it stays at" \
      "$((bad - 1)), and no /fail comes until it can"
  fi
  if ((bad >= bad_cycles)); then
    ping_health /fail "$why ($bad bad passes in a row)"
  else
    log "healthcheck: no ping this time ($why; $bad of $bad_cycles bad passes in a row)"
  fi
}

# En paralelo con las velas, para no gastar el minuto esperando a Healthchecks.
health &
health_pid=$!

# --- Las velas ----------------------------------------------------------------------------

# Pide a la API las velas de `barra` de start a end_ms y guarda la respuesta en seen/ con <fin> =
# end_ms. Deja en first_t y last_t la primera y la última apertura. Falla si la respuesta no queda
# en seen/: si no pudo escribirla (mkdir, gzip, sync o el enlace; el disco lleno, por ejemplo) o
# si ya había otra distinta con ese nombre. La misma, que ya estaba, vale.
ask() { # par, barra, start, end_ms
  local pair=$1 bar=$2 start=$3 end_ms=$4 body tmp hdr date_line server_s skew name dir
  first_t='' last_t=''
  body=$(printf '{"type":"candleSnapshot","req":{"coin":"%s","interval":"%s","startTime":%d,"endTime":%d}}' \
    "$coin" "$bar" "$start" "$end_ms")
  tmp=$work/tmp/$pair.$$
  hdr=$tmp.headers
  # Reintenta dentro del minuto (red, 5xx, 429): un ciclo perdido calla el aviso de esa vela.
  if ! curl -q --silent --show-error --fail --proto '=https' --tlsv1.2 --connect-timeout 5 \
    --max-time 10 --retry 2 --retry-delay 2 --retry-max-time 20 --max-filesize "$max_bytes" \
    --header 'Content-Type: application/json' --data-raw "$body" --dump-header "$hdr" \
    --output "$tmp" "$api" 2> >(while IFS= read -r line; do log "$pair: ${line:0:300}"; done); then
    log "$pair: the request failed"
    rm -f "$tmp" "$hdr"
    return 1
  fi
  # El nombre de la primera es la hora de este reloj, y el vivo rechaza un <fin> futuro: tiene
  # que ir bien.
  date_line=$(tr -d '\r' < "$hdr" | sed -n 's/^[Dd]ate: *//p' | tail -n 1)
  if [[ $date_line =~ ^[A-Z][a-z]{2},\ [0-9]{2}\ [A-Z][a-z]{2}\ [0-9]{4}\ [0-9:]{8}\ GMT$ ]] \
    && server_s=$(date -d "$date_line" +%s 2> /dev/null); then
    skew=$(($(date +%s) - server_s))
    if ((skew > max_skew_s || skew < -max_skew_s)); then
      log "$pair: the local clock is ${skew} s off the API's Date; not saving"
      rm -f "$tmp" "$hdr"
      return 1
    fi
    if [[ -e $work/no-date ]] && rm -f -- "$work/no-date"; then
      log "the API's answers have a Date again: the clock is checked again"
    fi
  elif [[ ! -e $work/no-date ]]; then
    # Una vez, hasta que vuelva (la marca dura entre pasadas): sin ella, cada minuto.
    log "the API's answer has no Date this script can read: the clock is not checked"
    : > "$work/no-date" || true
  fi
  rm -f "$hdr"
  # Una lista no vacía; lo demás (que sean velas posibles) lo comprueba el vivo al leerla.
  if [[ $(head -c 2 -- "$tmp") != '[{' || $(stat -c %s -- "$tmp") -gt $max_bytes ]]; then
    log "$pair: the response is not a list of candles; not saving"
    rm -f "$tmp"
    return 1
  fi
  name=$(date -u -d "@$((end_ms / 1000))" +%Y%m%dT%H%M%SZ).json.gz
  dir=$seen/$instrument/$bar/${name:0:8}
  # Aquí no vale set -e (ask va siempre tras un `if` o un `||`): cada paso, comprobado.
  if ! mkdir -p "$dir" || ! gzip -n -c < "$tmp" > "$tmp.gz" || ! sync -- "$tmp.gz"; then
    log "$pair: cannot write the response in seen/ (the disk full?); not saving"
    rm -f "$tmp" "$tmp.gz"
    return 1
  fi
  if ln -- "$tmp.gz" "$dir/$name" 2> /dev/null; then
    log "$pair: saved $bar/${name:0:8}/$name from $(date -u -d "@$((start / 1000))" +%FT%RZ)"
  elif [[ -f $dir/$name ]] && cmp -s -- "$tmp.gz" "$dir/$name"; then
    log "$pair: $name was already there"
  elif [[ -e $dir/$name || -L $dir/$name ]]; then
    log "$pair: another $name is already there; not saving"
    rm -f "$tmp" "$tmp.gz"
    return 1
  else
    log "$pair: cannot link $name in seen/ (the disk full?); not saving"
    rm -f "$tmp" "$tmp.gz"
    return 1
  fi
  first_t=$(grep -oE '"t": ?[0-9]{1,15}' "$tmp" | grep -oE '[0-9]+$' | sort -n | head -n 1 || true)
  last_t=$(grep -oE '"t": ?[0-9]{1,15}' "$tmp" | grep -oE '[0-9]+$' | sort -n | tail -n 1 || true)
  rm -f "$tmp" "$tmp.gz"
}

fetch_pair() { # barra
  local bar=$1 step=${step_ms[$1]} pair=$instrument-$1 want text value now_ms boundary floor
  local start older='' done_older
  want=$state/live/want/$pair
  [[ -e $want || -L $want ]] || return 0 # ninguna alarma lo vigila
  now_ms=$(date +%s%3N)
  boundary=$((now_ms / step * step)) # el cierre de la última vela cerrada
  # Ya tiene una respuesta con la vela que abre ahí: la anterior está cerrada.
  if text=$(read_small "$work/got-$pair") && [[ $text == "$boundary" ]]; then return 0; fi

  floor=$(((now_ms / step - (api_rows - 1)) * step)) # lo más viejo que cabe en una respuesta
  start=$floor
  if text=$(read_small "$want") && [[ $text =~ ^[0-9]{1,15}$ ]]; then
    value=$((10#$text))
    if ((value > now_ms || value % step != 0)); then
      log "$pair: want/ is not a possible start; asking for the whole window"
    elif ((value > floor)); then
      start=$value
    else
      # Tras una caída larga: lo de antes de la ventana, en una segunda petición (hasta otra
      # respuesta entera más atrás; lo que el vivo no reciba lo dice en un "missed").
      older=$((value > floor - api_rows * step ? value : floor - api_rows * step))
    fi
  else
    log "$pair: want/ is not a start time; asking for the whole window"
  fi

  ask "$pair" "$bar" "$start" "$(($(date +%s) * 1000))" || return 0
  if [[ -n $last_t ]] && ((10#$last_t >= boundary)); then
    printf '%s\n' "$boundary" > "$work/got-$pair.new"
    mv -f -- "$work/got-$pair.new" "$work/got-$pair"
  fi
  # La segunda acaba donde empieza la primera (el vivo descarta su última vela, la que podría
  # seguir abierta, y esa ya la trae la primera). Una vez por cada `want/`: si el vivo no avanza,
  # no se repite cada minuto.
  if [[ -n $older && -n $first_t ]] && ((older < 10#$first_t)); then
    if done_older=$(read_small "$work/older-$pair") && [[ $done_older == "$older" ]]; then
      return 0
    fi
    log "$pair: the live wants bars from before the window; a second request up to its start"
    if ask "$pair" "$bar" "$older" "$((10#$first_t))"; then
      printf '%s\n' "$older" > "$work/older-$pair.new"
      mv -f -- "$work/older-$pair.new" "$work/older-$pair"
    fi
  fi
}

for bar in 1m 5m 15m 30m 1h 4h 1d; do
  if ((SECONDS - started > deadline_s)); then
    log "out of time; $instrument-$bar and the rest wait for the next minute"
    break
  fi
  fetch_pair "$bar"
done

# --- La poda: lo de más de keep_days días, por la carpeta de su día ------------------------

# Una carpeta de día anterior al día de hace keep_days días solo tiene respuestas con un <fin>
# anterior a ese corte: lo mismo que poda live.prune, que en el servidor deja seen/ a su dueño.
cutoff=$(date -u -d "@$(($(date +%s) - keep_days * 86400))" +%Y%m%d)
for bar in "${!step_ms[@]}"; do
  for day in "$seen/$instrument/$bar"/*; do
    name=${day##*/}
    if [[ -d $day && ! -L $day && $name =~ ^[0-9]{8}$ && $name < $cutoff ]]; then
      rm -rf -- "$day"
      log "pruned $bar/$name"
    fi
  done
done

wait "$health_pid" || true
# Si ve su credencial (sin enseñarla): la primera instalación comprueba así que LoadCredential=
# funciona en el servidor (install.sh, checks.sh).
if [[ -z ${CREDENTIALS_DIRECTORY:-} || ! -e $CREDENTIALS_DIRECTORY/healthcheck-url ]]; then
  credential="credentials: none"
elif [[ -s $CREDENTIALS_DIRECTORY/healthcheck-url ]]; then
  credential="credentials: healthcheck-url (present)"
else
  credential="credentials: healthcheck-url (empty)"
fi
log "done in $((SECONDS - started)) s; $credential"
