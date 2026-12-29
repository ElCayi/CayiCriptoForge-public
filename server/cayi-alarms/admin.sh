#!/usr/bin/env bash
# Las órdenes pequeñas de las alarmas en el servidor, con lo ya instalado: las lanza
# scripts/deploy-alarms.sh, una conexión ssh cada una, como root (`status`, como ops) (docs/servidor.md, "Las alarmas").
#
#   admin.sh configs <commit> <directorio>  # los configs de ese commit (configs/alarms/*.toml)
#   admin.sh rearm <nombre>                 # reactiva una alarma "una vez" (Once-1)
#   admin.sh routes                         # routes.json, por stdin
#   admin.sh telegram-token                 # el token del bot, por stdin
#   admin.sh healthcheck alarms|notify      # la URL de su check, por stdin
#   admin.sh email-credentials              # la cuenta de correo, por stdin (email.sh dice cómo)
#   admin.sh email-off                      # quita el correo; Telegram sigue igual
#   admin.sh status                         # cómo está todo; vale sin root. Sale con 3 si falta
#                                           # por comprobar algo de las jaulas; como root lo prueba
#   admin.sh check                          # las jaulas, probadas desde dentro (jails.sh)
#   admin.sh test                           # un sobre de prueba al chat de las alarmas
#
# Lo que llega por stdin (el token, una URL, los ids de Telegram, la cuenta de correo) nunca va en un argumento ni sale
# en la salida. Root no abre nada dentro de las carpetas de los servicios: lo hace como su usuario
# (as_user, de checks.sh), para no seguir un enlace que hubiera plantado uno de ellos.
set -euo pipefail
umask 077
# Con la conexión cortada, escribir daría SIGPIPE, que mata bash sin deshacer lo que esté a medias.
# Ignorado, la escritura falla y el script sale por su trampa (como install.sh).
trap '' PIPE

base=/opt/cayi-alarms
configs=$base/configs
state=/var/lib/cayi-alarms
etc_alarms=/etc/cayi-alarms
etc_notify=/etc/cayi-notify
live_user=cayi-alarms
fetch_user=cayi-alarms-fetch
notify_user=cayi-notify
units_all=(cayi-alarms.timer cayi-alarms.service cayi-alarms-fetch.service
  cayi-alarms-prune.timer cayi-alarms-prune.service cayi-notify.service)

fail() {
  echo "admin: $*" >&2
  exit 1
}
[[ $EUID -eq 0 || ${1:-} == status ]] || fail "run it as root (only status works without it)"
[[ -e $base/current ]] || fail "the alarms are not installed (deploy-alarms.sh install)"
# shellcheck source=server/cayi-alarms/checks.sh
source "$base/current/checks.sh"
# shellcheck source=server/cayi-alarms/jails.sh
source "$base/current/jails.sh"
if [[ $EUID -ne 0 ]]; then
  # ops, del grupo del vivo (install.sh): lee él mismo lo que puede.
  as_user() {
    shift
    (cd / && "$@")
  }
fi
read_secret() { # una línea de stdin, de hasta 300 bytes
  local line
  IFS= read -r -n 300 line || [[ -n $line ]] || fail "nothing came on stdin"
  printf '%s' "$line"
}
# Lo que se escribe antes de ponerlo en su sitio (el token, una URL, los ids, la cuenta de correo): al
# salir, por donde sea, no queda. Con la conexión cortada también: SIGPIPE está ignorado, la
# escritura falla y `set -e` sale por esta trampa. `configs` pone la suya, y no usa esta lista.
unfinished=()
trap 'rm -rf -- "${unfinished[@]}"' EXIT
write_root_file() { # destino, contenido: root:root 0600, de forma atómica
  unfinished+=("$1.new")
  printf '%s\n' "$2" > "$1.new"
  mv -f -- "$1.new" "$1"
}
# Dice si el propio repartidor da por bueno un routes.json (cayi-notify check); si no, por qué.
check_routes() { as_user "$notify_user" "$base/current/bin/cayi-notify" check --routes "$1"; }
# Pone el routes.json que llega por stdin, si es bueno; si no, deja el de antes y sale con 1.
try_routes() {
  local new=$etc_notify/.routes.json.new
  unfinished+=("$new")
  head -c 8192 > "$new" && chgrp "$notify_user" "$new" && chmod 0640 "$new" \
    && check_routes "$new" && mv -f -- "$new" "$etc_notify/routes.json" \
    && echo "routes.json written"
}
put_routes() { try_routes || fail "the new routes.json was refused (above); nothing changed"; }
# El routes.json puesto, con el correo encendido para las alarmas si aún no dice nada de él (uno de
# antes de que hubiera correo).
routes_with_email() {
  /usr/bin/python3 -I -c '
import json, sys
routes = json.load(sys.stdin)
routes.setdefault("email", sys.argv[1])
routes["routes"]["alarms"].setdefault("email", True)
print(json.dumps(routes, separators=(",", ":")))' "$base/current/notify/email.sh" \
    < "$etc_notify/routes.json"
}
# Y sin nada del correo: como lo quiere una versión que no lo conoce, que se negaría a arrancar.
routes_without_email() {
  /usr/bin/python3 -I -c '
import json, sys
routes = json.load(sys.stdin)
routes.pop("email", None)
for route in routes["routes"].values():
    route.pop("email", None)
print(json.dumps(routes, separators=(",", ":")))' < "$etc_notify/routes.json"
}
# Lo último que dijo el repartidor de si el correo funciona, aunque sea de hace días: un fallo que
# dura se dice una sola vez.
email_said() { # líneas
  journalctl -u cayi-notify.service -n "$1" --no-pager -o short-iso --grep \
    '^cayi-notify: email: (on for|off: |the server takes|not working|works again|[0-9]+ (sent|stuck)|stopped)' \
    || true
}
# El repartidor arranca cuando tiene lo que necesita; si ya corría, se reinicia para que lea lo nuevo.
# Espera a su primer ciclo, que ya pregunta a Telegram: un token que Telegram no acepta se sabe
# aquí, y no con el primer aviso. En `email_state` queda si el correo entró en su cuenta.
email_state=off
restart_notify() {
  if [[ -s $etc_notify/telegram-token && -s $etc_notify/routes.json ]]; then
    systemctl enable cayi-notify.service > /dev/null 2>&1
    local since
    since=$(date +%s)
    systemctl restart cayi-notify.service
    local first=0
    notify_first_cycle "$since" || first=1
    journalctl -u cayi-notify.service --since "@$since" --no-pager -o cat || true
    ((first == 0)) || fail "Telegram does not take the bot token or routes.json (above): fix them"
    # LoadCredential= (el contenedor de prueba no pudo comprobarlo): sin el token, no entrega.
    notify_credentials "$since" "$live_user" "$fetch_user" || fail "cayi-notify does not get its token"
    if [[ -s $etc_notify/email ]]; then
      email_state=ok
      notify_email "$since" || email_state=bad
    fi
    # Con el token y routes.json ya puestos, se mira que solo los lee quien debe.
    local jails=0
    check_jails || jails=$?
    case $jails in
      0) ;;
      1) fail "cayi-notify is running, but the check of the jails fails (above)" ;;
      *)
        echo "cayi-notify is running with what you gave it. Something outside does not answer, so" \
          "its jail is not checked whole (above): deploy-alarms.sh check, later" >&2
        exit "$jails"
        ;;
    esac
    echo "the chat is only tried with a message: deploy-alarms.sh test"
  else
    if [[ -s $etc_notify/email ]]; then email_state=waiting; fi
    echo "cayi-notify still waits for the token and routes.json"
  fi
}

case ${1:-} in
  configs)
    commit=${2:-}
    dir=${3:-}
    [[ $commit =~ ^[0-9a-f]{40}$ ]] || fail "configs needs a full commit hash"
    [[ -f $dir/configs/alarms/live.toml && ! -L $dir/configs/alarms/live.toml ]] \
      || fail "no configs/alarms/live.toml in $dir"
    if [[ ! -e $configs/$commit ]]; then
      rm -rf "$configs/.new-$commit"
      install -d -m 0755 "$configs/.new-$commit"
      install -m 0644 "$dir"/configs/alarms/*.toml "$configs/.new-$commit/"
      mv -T "$configs/.new-$commit" "$configs/$commit"
    fi
    # Sin timer mientras dura, y sin conmutar con un ciclo en marcha. Al salir, por donde sea
    # (también con la conexión cortada), el timer vuelve como estaba y, si los configs nuevos no
    # llegaron a pasar su ciclo de prueba, también los de antes.
    previous=$(readlink "$configs/current" || true)
    timer_was=$(systemctl is-active cayi-alarms.timer 2> /dev/null || true)
    tested=0
    configs_back() {
      trap - EXIT
      set +e
      if ((!tested)) && [[ -n $previous && $(readlink "$configs/current") != "$previous" ]]; then
        ln -sfn "$previous" "$configs/.current-rollback"
        mv -T "$configs/.current-rollback" "$configs/current"
      fi
      if [[ $timer_was == active ]]; then systemctl start cayi-alarms.timer; fi
      set -e
    }
    trap 'configs_back; exit 1' EXIT
    systemctl stop cayi-alarms.timer
    wait_idle 330 || fail "nothing changed: try again later"
    ln -sfn "$commit" "$configs/.current-new"
    mv -T "$configs/.current-new" "$configs/current"
    echo "configs of $commit; active alarms:"
    grep -E '^[[:space:]]*config[[:space:]]*=' "$configs/current/live.toml" || echo "  (none)"
    # Un ciclo de prueba, como al instalar: un live.toml malo no arranca (1) y vuelve atrás. Un
    # par nuevo sale ciego (3) la primera vez: el segundo ya tiene sus velas.
    # Cómo fue lo dice last-cycle, que deja el ciclo (record-cycle.sh): una unidad oneshot que
    # acaba bien se descarga, y systemctl show ya no tiene sus datos. Solo vale uno que empezó
    # después de pedirlo (cycle_outcome).
    result=not-run status=-
    since=$(date +%s)
    for attempt in 1 2; do
      systemctl reset-failed cayi-alarms.service cayi-alarms-fetch.service > /dev/null 2>&1 || true
      started=$(date +%s)
      systemctl start cayi-alarms.service || true
      read -r result status _ \
        <<< "$(cycle_outcome "$(last_cycle "$state" "$live_user" || true)" "$started")"
      [[ $status == 3 && $attempt == 1 ]] || break
      echo "first cycle blind (a new pair has no candles yet): one more"
    done
    said=$(journalctl -u cayi-alarms.service --since "@$since" --no-pager -o cat || true)
    printf '%s\n' "$said"
    if [[ $result != success ]]; then
      jail_hint "$status" "$said" >&2
      configs_back
      fail "the test cycle failed (exit $status): back on the configs of ${previous:-nothing}"
    fi
    tested=1
    configs_back
    for d in "$configs"/*/; do
      d=${d%/}
      name=${d##*/}
      if [[ $name =~ ^[0-9a-f]{40}$ && $name != "$commit" && $name != "${previous:-}" ]]; then
        rm -rf "$d"
      fi
    done
    echo "configs $commit"
    ;;

  rearm)
    name=${2:-}
    [[ $name =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]] || fail "not an alarm name: $name"
    # La marca es once/<alarm_sha256>, con "<bar_close> <id> <nombre>" (docs/alarmas.md).
    # shellcheck disable=SC2016 # el programa de awk, entre comillas simples
    marks=$(as_user "$live_user" find "$state/live/once" -maxdepth 1 -type f \
      -regextype posix-extended -regex '.*/[0-9a-f]{64}' \
      -exec awk -v n="$name" '$3 == n {print FILENAME}' {} +) || true
    [[ -n $marks ]] || fail "no once mark for $name: it has not rung (or it is not a once alarm)"
    while IFS= read -r mark; do
      as_user "$live_user" rm -f -- "$mark"
      echo "rearmed $name (removed ${mark##*/})"
    done <<< "$marks"
    ;;

  routes)
    # El JSON lo hace deploy-alarms.sh con los ids que se le dan.
    put_routes
    restart_notify
    ;;

  telegram-token)
    token=$(read_secret)
    # La forma de un token de BotFather, como en telegram.sh. Nunca se enseña.
    [[ $token =~ ^[0-9]{1,20}:[A-Za-z0-9_-]{20,100}$ ]] \
      || fail "that does not look like a bot token; nothing changed"
    write_root_file "$etc_notify/telegram-token" "$token"
    ls -l "$etc_notify/telegram-token"
    restart_notify
    ;;

  healthcheck)
    case ${2:-} in
      alarms) target=$etc_alarms/healthcheck-url ;;
      notify) target=$etc_notify/healthcheck-url ;;
      *) fail "healthcheck alarms|notify" ;;
    esac
    url=$(read_secret)
    [[ $url =~ ^https://hc-ping\.com/[A-Za-z0-9_-]+(/[a-z0-9_-]+)?$ ]] \
      || fail "that is not an https://hc-ping.com/... URL; nothing changed"
    write_root_file "$target" "$url"
    ls -l "$target"
    if [[ $2 == notify ]]; then
      restart_notify
    else
      echo "the next cycle pings it (within a minute, if the timer is on)"
    fi
    ;;

  email-credentials)
    # Las cinco líneas de email.sh. Se miran en una carpeta aparte, solo de root, y con el propio
    # email.sh, que dice cuál está mal sin enseñarla. El salto final: que no llegó cortada.
    new=$etc_notify/.email.new
    rm -rf -- "$new"
    unfinished+=("$new")
    install -d -m 0700 "$new"
    head -c 2000 > "$new/email"
    if [[ ! -s $new/email || -n $(tail -c 1 "$new/email") ]] \
      || ! CREDENTIALS_DIRECTORY=$new bash "$base/current/notify/email.sh" format; then
      fail "that is not a mail account; nothing changed"
    fi
    if [[ -s $etc_notify/routes.json ]]; then
      with_email=$(routes_with_email) || fail "cannot read routes.json; nothing changed"
      put_routes <<< "$with_email"
    fi
    mv -f -- "$new/email" "$etc_notify/email"
    ls -l "$etc_notify/email"
    restart_notify
    case $email_state in
      ok) echo "ok: from now on, each new alert also goes by email: deploy-alarms.sh test" ;;
      waiting) echo "the login is checked when cayi-notify starts" ;;
      *)
        fail "the mail server does not let it in (above): email-credentials again, or email-off." \
          "Telegram goes on as before"
        ;;
    esac
    ;;

  email-off)
    # Primero la cuenta, que es lo que no puede quedarse. Vacía, no borrada: sin el archivo,
    # LoadCredential= no dejaría arrancar al repartidor.
    rm -rf -- "$etc_notify/.email.new"
    unfinished+=("$etc_notify/email.new")
    : > "$etc_notify/email.new"
    mv -f -- "$etc_notify/email.new" "$etc_notify/email"
    ls -l "$etc_notify/email"
    # Luego routes.json. Lo que para el correo es reiniciar sin cuenta, diga lo que diga ese archivo;
    # pero solo si vale: con uno malo, Telegram no volvería a arrancar.
    named=0
    if [[ -s $etc_notify/routes.json ]]; then
      if without=$(routes_without_email) && try_routes <<< "$without"; then
        :
      elif check_routes "$etc_notify/routes.json"; then
        named=1
      else
        fail "the account is gone from here, but routes.json is not valid (above), so cayi-notify" \
          "was NOT restarted: Telegram would stop. Until it restarts it goes on mailing with the" \
          "account it had. Put routes.json right (deploy-alarms.sh routes), which restarts it"
      fi
    fi
    restart_notify
    echo "ok: no email; its password is no longer here. Revoke it in the mail account too"
    if ((named)); then
      echo "WARNING: routes.json still names email, because without it cayi-notify refuses the file" \
        "(above). It changes nothing now, but a version without email would not start with it" >&2
    fi
    ;;

  test)
    # El sobre de prueba del README del repartidor ("Probar la ruta sin esperar a una alarma"),
    # sin sonido: lo deja el usuario del vivo, como sus sobres, y el repartidor lo lleva al chat.
    [[ -s $etc_notify/telegram-token && -s $etc_notify/routes.json ]] \
      || fail "cayi-notify has no bot token or routes.json yet (telegram-token, routes)"
    systemctl is-active --quiet cayi-notify.service || fail "cayi-notify is not running (status)"
    since=$(date +%s)
    id=test$since
    # shellcheck disable=SC2016 # lo expande el bash del vivo
    as_user "$live_user" bash -c '
      set -eu
      umask 027
      cd "$1"
      mkdir -p live/tmp
      printf "{\"v\":1,\"id\":\"%s\",\"source\":\"alarms\",\"urgent\":false,\"text\":\"%s\",\"text_pub\":\"%s\",\"data\":{\"kind\":\"test\"}}\n" \
        "$2" "test $2: the alarms reach this chat" "test $2: the alarms reach this inbox" \
        > "live/tmp/$2.json"
      ln "live/tmp/$2.json" "outbox/alarms/$2.json"
      rm "live/tmp/$2.json"' _ "$state" "$id"
    echo "test envelope $id in the outbox; waiting for cayi-notify to send it (up to 60 s)"
    for _ in $(seq 60); do
      lines=$(notify_journal "$since")
      if grep -qE "^cayi-notify: (alarms/$id: |chat -?[0-9]+: Telegram refuses)" <<< "$lines"; then
        break
      fi
      sleep 1
    done
    grep -E "^cayi-notify: (alarms/$id: |chat -?[0-9]+: |getUpdates: |Telegram: )" <<< "$lines" \
      || true
    grep -q "^cayi-notify: alarms/$id: sent" <<< "$lines" \
      || fail "the test envelope did not go out (above; journalctl -u cayi-notify)"
    echo "ok: Telegram took the test message. Now look, by eye:"
    echo "  1. \"test $id: the alarms reach this chat\" is in the alarms group (no sound);"
    echo "  2. in Healthchecks.io, the checks cayi-alarms and cayi-notify are \"up\" (green), not"
    echo "     \"new\": a check that never got a ping never alerts. cayi-notify pings within a"
    echo "     minute of this; cayi-alarms, at the next good live cycle (with its URL in place)."
    if [[ -s $etc_notify/email ]]; then
      echo "waiting for the test email (up to 60 s)"
      for _ in $(seq 60); do
        lines=$(notify_journal "$since")
        if grep -qE "^cayi-notify: email: (alarms/$id: |not working: )" <<< "$lines"; then break; fi
        sleep 1
      done
      grep -E '^cayi-notify: email: ' <<< "$lines" || true
      if ! grep -q "^cayi-notify: email: alarms/$id: sent" <<< "$lines"; then
        echo "what cayi-notify last said of email:"
        email_said 1
        fail "the test email did not go out (above). Telegram is fine"
      fi
      echo "ok: the mail server took the test email. By eye: \"[CCF] alarms · test $id…\" is in the"
      echo "  inbox, and not in spam."
    fi
    ;;

  status)
    echo "installed: $(readlink "$base/current"); configs: $(readlink "$configs/current")"
    for u in "${units_all[@]}"; do
      printf '%-28s %-10s %s\n' "$u" "$(systemctl is-enabled "$u" 2> /dev/null || true)" \
        "$(systemctl is-active "$u" 2> /dev/null || true)"
    done
    systemctl list-timers cayi-alarms.timer cayi-alarms-prune.timer --no-pager || true
    echo "active alarms:"
    grep -E '^[[:space:]]*config[[:space:]]*=' "$configs/current/live.toml" || echo "  (none)"
    if [[ $EUID -ne 0 && ! -x $state ]]; then
      echo "last live cycle: cannot look: $(id -un) is not in the group $live_user (install.sh" \
        "puts ops in it; it counts from the next login)"
    elif last=$(last_cycle "$state" "$live_user"); then
      last_cycle_text "$last" "$(date +%s)"
    else
      echo "last live cycle: none yet"
    fi
    if [[ $EUID -ne 0 && " $(id -nG) " != *" systemd-journal "* ]]; then
      echo "the journal: $(id -un) cannot read it, it is not in the group systemd-journal" \
        "(install.sh puts ops in it; it counts from the next login)"
    fi
    for u in cayi-alarms-fetch.service cayi-alarms.service cayi-notify.service; do
      echo "--- $u"
      journalctl -u "$u" -n 4 --no-pager -o short-iso || true
    done
    echo "--- email"
    email_said 5
    echo "--- the outbox (as $notify_user)"
    if [[ $EUID -ne 0 ]]; then
      echo "only root can see it: what rings or waits is in state/, which only $notify_user reads" \
        "(deploy-alarms.sh status --root)"
    else
      # Lo mismo que la receta del README del repartidor, "Ver lo pendiente". El vivo puede cambiar
      # un sobre por una tubería: solo se abren archivos, y con plazo.
      # shellcheck disable=SC2016 # lo expande el bash del repartidor
      as_user "$notify_user" bash -c '
        cd /var/lib/cayi-alarms || exit 1
        ringing=0 waiting=0 envelopes=0
        for f in outbox/alarms/*.json; do
          [ -e "$f" ] || continue
          envelopes=$((envelopes + 1))
          id=$(basename "$f" .json)
          if [ -e "state/alarms/$id.sent" ]; then
            if [ ! -e "state/alarms/$id.acked" ] && [ ! -e "state/alarms/$id.gaveup" ] \
              && [ -f "$f" ] && timeout 5 grep -q "\"urgent\":true" "$f"; then
              echo "ringing $id"
              ringing=$((ringing + 1))
            fi
          elif [ ! -e "state/alarms/$id.gaveup" ]; then
            echo "waiting $id"
            waiting=$((waiting + 1))
          fi
        done
        echo "$envelopes envelopes, $ringing ringing (urgent, sent, not acknowledged), $waiting waiting"
      ' || true
    fi
    echo "--- disk"
    as_user "$live_user" du -sh "$state/live" "$state/seen" "$state/outbox" 2> /dev/null || true
    du -sh "$base" 2> /dev/null || true
    df -h /var/lib | tail -n 1
    echo "--- the sshd reserve (the host's, not the alarms')"
    sshd_reserve "$(systemctl show -p MainPID --value ssh.service)" || true
    echo "--- the jails"
    if [[ $EUID -eq 0 ]]; then recheck_jails; fi
    jails_report || exit
    ;;

  check)
    check_jails || exit
    jails_report
    ;;

  *)
    fail "usage: admin.sh configs <commit> <dir> | rearm <name> | routes | telegram-token | healthcheck alarms|notify | email-credentials | email-off | status | check | test"
    ;;
esac
