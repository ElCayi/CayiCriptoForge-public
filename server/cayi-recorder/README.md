# cayi-recorder, el grabador de Hyperliquid

Graba en `north` lo que la API de Hyperliquid deja de dar con el tiempo: con esos datos se juzgan las
estrategias. Sustituye a `server/hl-recorder` (Python, en SOUTH). **Sin instalar aún en ningún sitio:** se hace
con `scripts/deploy-recorders.sh` (docs/servidor.md, "Los grabadores de north").

```
cayi-recorder candles --dir /var/lib/hl-recorder    # una pasada y acaba; la lanza un temporizador
cayi-recorder mark    --dir /var/lib/hl-recorder    # siempre en marcha: el mark y el oráculo
cayi-recorder mark    --dir … --seal                # solo sella lo que dejó uno parado, y sale
```

Sale con 0 si grabó todo (o si lo pararon con SIGTERM); 1 si algo no se grabó o vino con algo que mirar (el
motivo, en el journal); 2 si la carpeta o los argumentos no sirven; 3 si ya hay otro.

Cómo se construye (solo con `nix build .#cayi-recorder`, nunca `cargo`), su única dependencia y cómo subirla:
[README de cayi-notify](../cayi-notify/README.md). Las dos llevan la misma versión de `serde_json`.

## `candles`: qué hace una pasada

| qué | cada cuánto | desde dónde pide |
|---|---|---|
| `candles/<intervalo>/`, los 7 | cada pasada | la última grabada menos 60 velas (1m, 5m, 15m) o 6 (las demás). Sin nada, o si el último archivo no se entiende, la ventana entera |
| `funding/` | cada hora, hasta tener el pago de la hora | el último pago menos 2 h. La primera vez, desde el 2023-05-12: unas 64 páginas, unos 5 min |
| `meta/`, `fees/` | la primera pasada del día (UTC) | |

Que una cosa falle no impide las demás. La red es de `curl`, la compresión de `gzip` y el disco libre lo
dice `stat`: los tres, de Debian.

**Nunca sella un dato malo.** Antes de escribir comprueba lo mismo que la ingesta del PC (`contract.rs`):
allí, un archivo con otra forma es un incidente y bloquea. Además:

- Las velas recién cerradas tienen que volver en el archivo siguiente. Si la API contesta sin ellas, no se
  sella y se repite en la pasada siguiente. No se pierde nada: siguen en la ventana de la API, y cuando
  salgan de ella, el PC ya admite que falten.
- Si faltan velas (en medio, o al principio de la ventana entera) o dos pagos de funding seguidos, lo pide otra
  vez a los 10 s, sin sellar la primera respuesta. Si sigue faltando, sella la que menos huecos tenga, porque lo
  demás es bueno. Lo que caiga en el solape lo pide la pasada siguiente, y es un fallo como otro cualquiera;
  **lo que quede más atrás no lo vuelve a pedir nadie: está perdido, y avisa en esa misma pasada**. Dos pagos de
  funding seguidos, siempre.
- No graba con el reloj a más de 60 s del `Date` de la API, con menos de 200 MB libres, ni una respuesta de
  más de 21 min después de su `<fin>`. Sin un `Date` que se entienda, graba y lo dice.

**Nunca pierde ni reescribe uno bueno.** Escribe en `tmp/`, fsync, lo lee de vuelta, `link()` y fsync de la
carpeta. `link()` falla si el nombre ya existe. Si lo matan, queda como mucho un temporal, que borra la
pasada siguiente.

**La API.** Menos de 600 de peso por minuto, de los 1200 de la IP: la otra mitad es de las alarmas. Lo
pedido en el último minuto se apunta en `tmp/weights`, así que cuenta también tras una pasada cortada. Tres
intentos por petición, con 20 y 40 s de espera, si falla la red, un 5xx o un 429. Pasados 12 min no
empieza nada: acaba antes de 14.

**El aviso, a dos checks**, para que un fallo que no corre prisa no tape a uno que sí (Healthchecks solo manda un
correo cuando un check cambia de estado):

| credencial | de qué | |
|---|---|---|
| `healthcheck-url` | las velas, los 7 intervalos | lo que la API deja de dar se pierde: 1m, a los 3,5 días |
| `healthcheck-url-extras` | `funding`, `meta` y `fees` | casi nada corre prisa |

- Cada uno recibe un ping si lo suyo fue bien, y lleva su propia cuenta. Un fallo que la pasada siguiente repite
  (la red, un 429) no hace ping y ya; desde la segunda pasada mala seguida, `/fail` con el motivo. **Lo que se ha
  perdido manda `/fail` a la primera**, y se apunta en `tmp/lost` (o `lost-extras`), justo antes de sellar, hasta que el
  aviso llega: si la pasada muere, acaba mal o Healthchecks no contesta, lo dice la siguiente. Si muere antes de
  sellar no se ha perdido nada, y no lo dice. Qué hacer con cada motivo, abajo.
- Lo que es de toda la pasada (el disco, el reloj, la carpeta) va a los dos.
- **Con una sola que valga, nada se calla:** va todo a ella, con una sola cuenta, y el journal lo dice en cada
  pasada. No vale la que no es una URL de `hc-ping.com`, ni la segunda si es la misma que la primera: el «bien» de uno
  taparía el `/fail` del otro. Sin ninguna, todo sale solo en el journal.
- Las URL se leen de `$CREDENTIALS_DIRECTORY`, solo valen las de `hc-ping.com`, y no salen nunca en argv, en el entorno
  ni en el journal. No usa el `healthcheck.sh` de cayi-notify: ese no sabe decir `/fail`.

**Medido** (2026-12-27, API de verdad, desde el PC): la primera pasada, 6 min, 3545 de peso y 1,4 MB; una
normal, 3 s, 150 de peso y 7 kB (28 kB en disco). De memoria, el binario y su hijo, 7 MB; con la peor
respuesta posible, 23.

## Lo que necesita su unidad: `candles`

- `--dir` tiene que existir. Dentro, `candles/`, `funding/`, `meta/`, `fees/` y `tmp/`: las crea él si puede
  escribir ahí; si la carpeta es de root, las crea la instalación, de su usuario.
- `tmp/` y las demás, en el mismo punto de montaje: si no, `link()` falla con `EXDEV`. Ojo:
  `ReadWritePaths=` monta cada ruta por separado, así que lleva una sola, la carpeta de arriba.
- En el PATH, `curl`, `gzip` y `stat`. `TimeoutStartSec=` por encima de 14 min.
- `UMask=0022`, **también en la de `mark`**: ops tiene que poder leerlo todo, y con una sola carpeta cerrada
  `hl-send.sh` no manda nada. Lo que crea el binario queda en 0755 y 0644 con cualquier umask; esto es la segunda
  barrera, y vale para lo que cree la instalación.
- Sus dos credenciales, `healthcheck-url` y `healthcheck-url-extras`: dos checks distintos, los dos con periodo de
  15 min, que es lo que tarda en volver una pasada.
  - El de las velas, con **gracia de 30 min**. Una mala suelta deja 30 min entre dos pings buenos: con 20 de gracia
    quedarían 5 de margen, que se comen los reintentos y el azar del temporizador. Calculado, sin medir.
  - El otro, con **gracia de 1 día (propuesta)**. La gracia solo cuenta para el silencio: un `/fail` avisa al momento.
    Si calla todo el servicio, ya lo dice el de las velas a los 45 min, y así no llegan dos correos por lo mismo;
    si calla solo este, lo más que se pierde es una foto diaria de `meta` y `fees`.

## `mark`: siempre en marcha

Una conexión websocket a `activeAssetCtx` de BTC, un mensaje por segundo. **Escribe lo mismo que
`hl_mark_recorder.py`, byte a byte**: el formato, la cobertura y sus porqués, en
docs/servidor.md, "El grabador del mark". Aquí, lo que cambia.

**Quién hace qué.** Nada de lo que tarda puede retrasar la hora de llegada de un precio:

| hilo | qué hace |
|---|---|
| el que lee (`tls.rs`) | lee de `openssl` y apunta la hora. Nada más |
| el bucle (`mark.rs`) | entiende los mensajes, escribe, sella, reconecta y le dice a systemd que sigue vivo |
| uno por encargo (`system.rs`) | el reloj (`curl`), el disco libre (`stat`) y el aviso (`curl`) |

Si el bucle se atrasa (sellando, o con el disco lento), lo que espera guarda su hora, y lo que él apunta
lleva la del momento en que pasó.

**La conexión es de `openssl s_client`**, un hijo; el websocket, de `ws.rs`. Sus opciones, una a una, en
`tls.rs`. Dos que no se pueden quitar: `-nocommands`, sin la cual una línea nuestra que empiece por `Q`
corta la conexión, y `-no_ign_eof`, que lo hace salir si a nosotros nos matan. Un certificado caducado, de
otro nombre o que no firma una CA del sistema no graba nada. Lo que `openssl` diga por stderr sale en el
journal al cerrarse, en una línea.

**Un corte cuesta segundos.** Si `openssl` muere, si en 10 s no llega un precio o si no acepta en 5 s lo que
se le manda, se le mata y se reconecta con las esperas de siempre (2, 4… 60 s). Abrir: 10 s por IPv4 y, si
el servidor no contesta, otros 10 por IPv6 (`openssl` prueba las direcciones sin plazo).

**Lo que no se puede sellar no se pierde ni para la grabación:** se queda en `marks-tmp/`, se dice (journal
y `/fail`) y se vuelve a intentar cada hora y al arrancar. Antes de borrar el original comprueba el gzip.

**El aviso.** Un ping cuando pasan 5 min desde el último aviso sin un hueco de más de 10 s, con el reloj
comprobado y **sin ninguna hora acabada por sellar**, sea de este arranque o de otro. `/fail`, con el motivo, si
algo no se puede sellar (y no vuelve el bueno hasta que se selle: lo intenta en cada cambio de hora y al
arrancar), o si una hora acaba por debajo del 90 %. Esto último, salvo en la primera de su vida, que empieza a
medias: la primera es la que no tiene nada grabado de otra hora, así que reiniciar en ella no la hace fallar.

**Los topes:** 64 kB por mensaje, 32 MB por hora y 200 MB libres; pasado uno de los dos últimos deja de
escribir lo que manda el servidor (`paused`) hasta que se arregle. Si no puede escribir ni una línea, sale
con 1 y systemd lo relanza.

**Medido** (dic-2026) en 45 min contra la API de verdad, a la vez que el de Python: los mismos 2659 mensajes
al byte, y el par que le falta a cada uno es de los 3 s que tardó en volver de un corte de Hyperliquid (uno
cada uno, a distinta hora). Pasar por `openssl` añade menos de 0,1 ms a la hora de llegada. De memoria, los
dos procesos, 7 MB sin crecer (Python, 21); al sellar la hora más grande posible, 14.

## Lo que necesita su unidad: `mark`

- `Type=notify`, `NotifyAccess=main`, `WatchdogSec=60`, `Restart=always` y `RestartSec=10`. Con `AF_UNIX` en
  `RestrictAddressFamilies=`: también habla por ahí con `openssl` y `gzip`.
- **`KillMode=mixed`**: con el de fábrica, SIGTERM llega también al `gzip` que esté sellando. No se perdería
  nada, pero esa hora no se sellaría hasta el arranque siguiente. `TimeoutStopSec=60`.
- `marks/` y `marks-tmp/`, de su usuario y en el mismo punto de montaje (ojo con `EXDEV`, arriba). Al arrancar
  prueba a enlazar de una a otra: si no puede, lo dice y manda `/fail`.
- En el PATH, `openssl`, `curl`, `gzip` y `stat`. La CA del sistema, legible.
- El binario, en una carpeta con el commit por nombre: es el `code` de la línea `start`.
- La credencial `healthcheck-url`, la de **su** check. Periodo de 5 min y **gracia de 10**.
  Repetida la regla sobre 38 días de grabaciones (2,9 millones de precios, 27 huecos de más de
  10 s): con 5 min de gracia, 5 avisos, 4 de ellos falsos (de 10,0 a 11,7 min entre pings); con 10, uno, el
  corte largo. Con 5 basta un corte de más de 10 s justo cuando toca el ping; con 10 hace falta uno de
  más de 5 min, o dos seguidos. A cambio, un parón se sabe 5 min más tarde.

## Si llega un `/fail`

El correo trae el motivo; el journal, el detalle. Sin `/fail` y sin pings, el servicio no corre, se cuelga o no
tiene red: `systemctl status` y `journalctl -u`. «Margen» es lo que se puede tardar sin perder nada. La API da
las últimas 5000 velas: 3,5 días en 1m, 17 en 5m, 52 en 15m, 104 en 30m, 208 en 1h, más de 2 años en 4h y todo
en 1d.

**De `candles`, al check de las velas** (delante va el intervalo: `1m`…). `HTTP 4…`, `not a possible…` y demás van
detrás de `NOT RECORDED`:

| motivo | ¿se arregla solo? | margen | qué hacer |
|---|---|---|---|
| `recorded, but the API did not give N of the candles asked for` | no: nadie las volverá a pedir | el de su intervalo | la receta de abajo |
| `recorded, but without N candles that the next pass will ask for again` | sí: la API va retrasada, o no las tiene aún | el solape: 1 h en 1m, 5 h en 5m, 15 h en 15m | nada. Si siguen faltando al salir del solape, llega el de arriba |
| `… N candles since … are older than what the API keeps` | no | ninguno: han salido de la API | nada que recuperar aquí. Mirar si las tiene la copia de otro grabador |
| `3 attempts failed, the last with: …` | sí, cuando vuelva la red o la API | el de su intervalo | si dura horas, `curl -I https://api.hyperliquid.xyz` desde north y el estado de Hyperliquid. Un `HTTP 429` que dura: algo más pide desde esa IP |
| `HTTP 4…`, `not a possible …`, `an empty list of candles` | si es de un momento | el de su intervalo | si se repite, la API ha cambiado de forma: guardar una respuesta y cambiar `contract.rs` **y** la ingesta del PC |
| `the response lacks the candle opening …` | sí: se vuelve a pedir | el de su intervalo | si se repite, comparar con la web de Hyperliquid: la API ha dejado de dar una vela que dio |
| `the local clock is N s off …` (**a los dos**), `answered N s after …` | no, si es el reloj | el de su intervalo | `timedatectl` en north: que `chrony` o `timesyncd` esté sincronizado |
| `only N bytes free` (**a los dos**) | no | el de su intervalo | `df -h` y hacer sitio. Lo grabado no se borra |
| `cannot create…`, `cannot write…`, `cannot link…`; `cannot record in …` (este, **a los dos**) | no | el de su intervalo | permisos o montaje: arriba, "Lo que necesita su unidad" |
| `out of time in this pass` | sí | el de su intervalo | si se repite, la API o el disco van muy lentos |
| `… already exists; it is never overwritten` | sí | el de su intervalo | el reloj ha vuelto atrás: `timedatectl` |

**De `candles`, al de `funding`, `meta` y `fees`** (delante va cuál de ellos). Nada de esto corre prisa: la API guarda
toda la historia del funding, y de `meta` y `fees` se pierde una foto por cada día (UTC) entero sin grabarla.

| motivo | ¿se arregla solo? | qué hacer |
|---|---|---|
| `recorded, but the API did not give N payments after …` | no | se piden desde el PC cuando se usen |
| `the API gives no new payments; the last one is …` | sí, cuando los dé | si dura un día, mirar si Hyperliquid ha cambiado el funding |
| `not a meta response…`, `N markets called BTC`, `no feeSchedule…`, `not a possible BTC funding payment…` | casi nunca: la API ha cambiado de forma | guardar una respuesta y cambiar `contract.rs` **y** la ingesta del PC. Mientras, el check sigue en rojo y no tapa las velas |
| `the whole pass: …` | según el motivo | es el disco o el reloj: lo mismo que dice el de las velas |
| los demás | como arriba | como arriba, sin prisa |

**De `mark`.** Aquí no hay margen: lo que no se graba en su momento no existe. Lo que está sin sellar sí está
grabado.

| motivo | ¿se arregla solo? | qué hacer |
|---|---|---|
| `cannot seal …`, `cannot link from marks-tmp/ …` | no | no se pierde nada: está en `marks-tmp/`. Permisos, montaje o disco (`df -h`). Arreglado, `systemctl restart`: lo sella al arrancar. Hasta entonces no vuelve el ping bueno. Si es siempre el mismo archivo, y los permisos y el disco están bien, sacarlo de `marks-tmp/` a otra carpeta, **sin borrarlo** (no hay otra copia), y `systemctl restart` |
| `no time left to seal …` | sí, en el cambio de hora siguiente | si se repite, el disco va muy lento |
| `hour …: coverage N%…` | la hora queda como está | leer el resto de la línea: `disconnects` y `max gap`, la red o Hyperliquid; `clock skew` u `unknown`, el reloj (`timedatectl`); y en el journal, `paused`, el disco lleno |

**Recuperar velas que faltan**, mientras la API las tenga: se graba a mano la ventana entera, como un archivo más.
En north, en un `bash` con el usuario del servicio (`runuser -u <usuario> -- bash`), entre dos pasadas:

```bash
D=/var/lib/hl-recorder I=1m   # la carpeta y el intervalo
set -o pipefail
s=$(date -u +%s) && name=$(date -u -d "@$s" +%Y%m%dT%H%M%SZ).json.gz && umask 022
curl -q -sS --fail -H 'Content-Type: application/json' https://api.hyperliquid.xyz/info \
  -d '{"type":"candleSnapshot","req":{"coin":"BTC","interval":"'$I'","startTime":0,"endTime":'$s'000}}' |
  gzip -n > "$D/tmp/by-hand" &&
  n=$(gzip -dc "$D/tmp/by-hand" | grep -o '"t":' | wc -l) && echo "$n candles" &&
  ((n >= $([[ $I == 1d ]] && echo 2300 || echo 4990))) && ln "$D/tmp/by-hand" "$D/candles/$I/$name" && echo "sealed $name"
rm -f "$D/tmp/by-hand"
```

Tienen que salir 5000 velas (en 1d, más de 2300) y `sealed`. Si no sale `sealed`, no ha puesto nada: repetirlo.
El `--pull` siguiente lo trae y lo comprueba como los demás.

## Cómo se prueba

- `nix build` corre los tests del crate, con la API, la conexión y el reloj simulados y el `gzip` de verdad:
  entre ellos, la historia entera del funding, una semana de cada orden con la memoria plana y miles de
  conexiones sin un descriptor ni un proceso de más.
- `tests/test_cayi_recorder.py`, las velas: el binario con su `curl` contra una API falsa por HTTPS. Lo que
  graba pasa por `scripts/hl-send.sh` y por la ingesta sin un aviso; lo matan en cada punto en que espera a
  un programa; y se le dan respuestas malas, enormes y hechas para llenar la memoria.
- `tests/test_cayi_recorder_mark.py`, el mark: el binario con su `openssl` contra un websocket falso, **a la
  vez que el de Python**, con tramas partidas, basura y cortes: graban lo mismo. Y certificados malos, un
  `openssl` muerto o parado, y muertes al grabar y al sellar. El de que no manda un ping bueno con algo sin
  sellar espera 5 min y medio de verdad: `pytest -m slow tests/test_cayi_recorder_mark.py`.
- `src/mark/golden.json`: un guion de hora y media (con cortes, un cambio de hora y un salto del reloj) y lo
  que sella el de Python con él. Cada grabador lo repite en sus tests, y los dos dan esos bytes
  (`tests/mark_golden.py`).
