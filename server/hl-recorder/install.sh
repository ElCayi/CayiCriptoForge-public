#!/usr/bin/env bash
# Instala o actualiza los grabadores de Hyperliquid (velas y mark) en el servidor. Corre como
# root, y lo lanza scripts/deploy-hl-recorder.sh desde el PC con el código de un commit de
# origin/main ya extraído en un directorio temporal (docs/servidor.md).
#
#   install.sh <commit> <directorio con el código>
#
# Primero comprueba todo sin tocar nada (salvo parar el grabador del mark mientras tanto); luego
# añade lo que falte (el usuario hl-recorder y el código en /opt/hl-recorder/<commit>), conmuta
# (unidades y el symlink current), graba una vez con cada uno y verifica que ops lee lo grabado.
# Si una grabación de prueba falla, vuelve a la versión anterior (o lo quita todo, si era la
# primera instalación) y sale con 1. Los datos grabados nunca se tocan.
# -E: la trampa de ERR también salta dentro de funciones.
set -Eeuo pipefail
umask 022
# Si se corta la conexión, escribir en la salida daría SIGPIPE, que mata bash sin pasar por la
# vuelta atrás. Ignorado, la escritura falla con EPIPE: un error más, que dispara la trampa de ERR.
# Los hijos heredan el ignorado y fallan igual.
trap '' PIPE

base=/opt/hl-recorder
units=/etc/systemd/system
state=/var/lib/hl-recorder
service_user=hl-recorder
reader=ops # quien trae los datos al PC
mark=hl-mark-recorder.service
units_installed=(hl-recorder.service hl-recorder.timer "$mark")
files=(hl_recorder.py hl_mark_recorder.py "${units_installed[@]}" install.sh uninstall.sh)

fail() {
  echo "install: $1" >&2
  exit 1
}

commit=${1:-}
src=${2:-}
[[ $commit =~ ^[0-9a-f]{40}$ ]] || fail "the first argument must be a full commit hash"
[[ $EUID -eq 0 ]] || fail "run it as root"
[[ -d $src ]] || fail "$src is not a directory"
for f in "${files[@]}"; do
  if [[ ! -f $src/$f || -L $src/$f ]]; then
    fail "$src/$f is missing or not a regular file"
  fi
done
id -u "$reader" > /dev/null 2>&1 || fail "user $reader does not exist"

echo "== 1. Checks (nothing changes yet, but the mark recorder stops meanwhile)"
/usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
  || fail "/usr/bin/python3 must be 3.11 or newer"
for f in hl_recorder.py hl_mark_recorder.py; do
  /usr/bin/python3 -I -c 'import sys; compile(open(sys.argv[1]).read(), sys.argv[1], "exec")' \
    "$src/$f"
done
systemd-analyze verify "${units_installed[@]/#/$src/}"
# El grabador del mark no para nunca: al sellar, un archivo tiene dos nombres un instante, y la
# comprobación de hardlinks se negaría sin motivo. Se para antes y, si se sale antes de conmutar,
# vuelve a grabar con el código de antes; desde la conmutación, se reinicia siempre (el código
# nuevo, o el de antes al volver atrás).
mark_was=$(systemctl is-enabled "$mark" 2> /dev/null || true)
mark_stopped=0
restart_mark() {
  if ((mark_stopped)) && [[ $mark_was == enabled ]]; then
    systemctl restart "$mark" || echo "install: could not restart $mark" >&2
  fi
}
trap restart_mark EXIT
if systemctl cat "$mark" > /dev/null 2>&1; then
  systemctl stop "$mark"
  mark_stopped=1
fi
# Con ellos a 1, el servicio no puede enlazar ni seguir archivos ajenos en su directorio.
for knob in protected_hardlinks protected_symlinks; do
  [[ $(< "/proc/sys/fs/$knob") == 1 ]] || fail "fs.$knob must be 1 (sysctl)"
done
# Al arrancar, systemd hace suyo todo $state con un chown recursivo que sigue los hardlinks
# (comprobado con systemd 257): uno a un archivo de root se lo regalaría a hl-recorder.
if [[ -d $state ]]; then
  linked=$(find "$state" -xdev -type f -links +1 -print)
  [[ -z $linked ]] || fail "files with more than one hard link in $state, not touching it:"$'\n'"$linked"
fi
echo "ok: python3 $(/usr/bin/python3 -I -c 'import platform; print(platform.python_version())')," \
  "code compiles, units verify, protected links, no hard links in $state"

echo "== 2. User $service_user and code in $base/$commit"
if ! id -u "$service_user" > /dev/null 2>&1; then
  useradd --system --user-group --home-dir /nonexistent --no-create-home \
    --shell /usr/sbin/nologin "$service_user"
  echo "created system user $service_user"
fi
install -d -m 0755 "$base"
if [[ -e $base/$commit ]]; then
  for f in "${files[@]}"; do
    cmp -s "$src/$f" "$base/$commit/$f" || fail "$base/$commit/$f differs from the commit"
  done
  echo "$base/$commit already there and identical"
else
  rm -rf "$base/.new-$commit"
  mkdir -m 0755 "$base/.new-$commit"
  for f in "${files[@]}"; do
    install -m 0644 "$src/$f" "$base/.new-$commit/$f"
  done
  mv -T "$base/.new-$commit" "$base/$commit"
  echo "copied to $base/$commit"
fi

echo "== 3. Switch to $commit"
previous=$(readlink "$base/current" || true)
timer_was=$(systemctl is-enabled hl-recorder.timer 2> /dev/null || true)
backup=$(mktemp -d)
for u in "${units_installed[@]}"; do
  if [[ -f $units/$u ]]; then cp -p "$units/$u" "$backup/$u"; fi
done

# Si algo falla desde aquí hasta activar el timer (o se corta la conexión), se deshace la
# conmutación: lo anterior vuelve tal cual. La vuelta atrás intenta todos sus pasos aunque falle
# alguno.
rollback() {
  trap - ERR INT TERM HUP
  set +e
  echo "install: rolling back" >&2
  # Lo que corra del mark es el código nuevo (paso 6).
  systemctl disable --now "$mark" > /dev/null 2>&1 || true
  if [[ -n $previous ]]; then
    ln -sfn "$previous" "$base/.current-rollback"
    mv -T "$base/.current-rollback" "$base/current"
    for u in "${units_installed[@]}"; do
      if [[ -f $backup/$u ]]; then
        cp -p "$backup/$u" "$units/$u"
      else
        rm -f "$units/$u"
      fi
    done
    systemctl daemon-reload
    # El timer, como estaba: el paso 5 pudo activarlo.
    if [[ $timer_was == enabled ]]; then
      systemctl enable --now hl-recorder.timer
    else
      systemctl disable --now hl-recorder.timer
    fi
    # Y el mark, con el código de antes, si grababa antes (una versión sin él no lo tiene).
    if [[ $mark_was == enabled && -f $units/$mark ]]; then
      systemctl enable "$mark"
      systemctl restart "$mark"
    fi
    systemctl reset-failed "$mark" > /dev/null 2>&1 || true
    echo "install: back on ${previous}; $base/$commit stays for inspection" >&2
  else
    systemctl disable --now hl-recorder.timer > /dev/null 2>&1 || true
    rm -f "${units_installed[@]/#/$units/}" "$base/current"
    systemctl daemon-reload
    systemctl reset-failed hl-recorder.service "$mark" > /dev/null 2>&1 || true
    echo "install: first install undone (user $service_user and $base/$commit stay)" >&2
  fi
  rm -rf "$backup"
}
# Desde aquí, el grabador del mark lo vuelve a lanzar el paso 6 o la vuelta atrás; hasta aquí
# (también si falla el respaldo de arriba), la trampa de EXIT.
trap - EXIT
# En un `$( … )` (-E lleva la trampa ahí) solo se sale: si no, la vuelta atrás correría dos veces,
# y la segunda, ya sin la copia, borraría las unidades de antes.
trap 'if ((BASH_SUBSHELL)); then exit 1; fi; rollback; exit 1' ERR INT TERM HUP

for u in "${units_installed[@]}"; do
  install -m 0644 "$base/$commit/$u" "$units/.$u.new"
  mv -T "$units/.$u.new" "$units/$u"
done
ln -sfn "$commit" "$base/.current-new"
mv -T "$base/.current-new" "$base/current"
systemctl daemon-reload

echo "== 4. Test recording (systemctl start waits for it)"
if ! systemctl start hl-recorder.service; then
  journalctl -u hl-recorder.service -n 30 --no-pager >&2 || true
  false # dispara la vuelta atrás
fi
journalctl -u hl-recorder.service -n 9 --no-pager -o cat

echo "== 5. Timer"
systemctl enable --now hl-recorder.timer
systemctl is-enabled hl-recorder.timer
systemctl is-active hl-recorder.timer
systemctl list-timers hl-recorder.timer --no-pager

echo "== 6. Mark recorder (restarted, so that the new code runs; then a test recording)"
# La hora de cada mark es la de llegada al servidor: su reloj tiene que ir con NTP.
timedatectl status || echo "(timedatectl failed: check NTP by hand)"
systemctl enable "$mark"
systemctl restart "$mark" # Type=notify: espera a que diga que está listo
# Unos segundos de precios en el temporal de la hora...
prices=0
for _ in $(seq 60); do
  tmp=$(find "$state/marks-tmp" -maxdepth 1 -name '*.jsonl' | sort | tail -n 1)
  prices=$(if [[ -n $tmp ]]; then grep -c '"mark"' "$tmp" || true; else echo 0; fi)
  ((prices >= 3)) && break
  sleep 1
done
if ((prices < 3)); then
  echo "install: the mark recorder wrote $prices prices in 60 s" >&2
  journalctl -u "$mark" -n 30 --no-pager >&2 || true
  false # dispara la vuelta atrás
fi
# ...y un reinicio, que los sella: el archivo sellado más nuevo es el de esta prueba.
systemctl restart "$mark"
sealed=$(find "$state/marks" -maxdepth 1 -name '*.jsonl.gz' | sort | tail -n 1)
sealed_prices=0
if [[ -n $sealed ]]; then sealed_prices=$(zcat "$sealed" | grep -c '"mark"' || true); fi
if ((sealed_prices < 3)); then
  echo "install: the sealed file ${sealed:-(none)} has $sealed_prices prices" >&2
  false
fi
systemctl is-enabled "$mark"
systemctl is-active "$mark"
echo "ok: $sealed_prices prices sealed in $sealed"
trap - ERR INT TERM HUP
rm -rf "$backup"

echo "== 7. Can $reader read what was recorded? (measured as $reader)"
# Desde /: runuser se queda en la carpeta de root, que ops no puede abrir, y find avisaría de que
# no puede volver a ella.
as_reader() { (cd / && runuser -u "$reader" -- "$@"); }
unread=0
for dir in "$state"/candles/*/ "$state"/marks/; do
  newest=$(as_reader find "$dir" -maxdepth 1 -name '*.gz' | sort | tail -n 1) \
    || true # si ops no puede entrar, find falla: se cuenta abajo
  if [[ -n $newest ]] && as_reader gzip -t "$newest"; then
    echo "ok: $newest"
  else
    echo "NOT READABLE by $reader: ${newest:-nothing in $dir}" >&2
    unread=1
  fi
done

echo "== 8. Old versions (kept: current and the previous one)"
for d in "$base"/*/; do
  d=${d%/}
  name=${d##*/}
  if [[ $name =~ ^[0-9a-f]{40}$ && $name != "$commit" && $name != "${previous:-}" ]]; then
    rm -rf "$d"
    echo "removed $d"
  fi
done
ls -l "$base"

if ((unread)); then
  fail "installed and recording, but $reader cannot read the data (see above)"
fi
echo "installed $commit"
