# cayi-notify, el repartidor de avisos

El primer Rust del proyecto y la plantilla de los que vengan. Lee la bandeja de sobres que dejan
los productores (hoy las alarmas, `cayiforge.alarms.live`; luego la incubación) y los lleva a
Telegram y, si se pone una cuenta, también al correo ("El correo"). **Él no tiene red ni TLS**: todo lo que sale a internet lo hace un script de bash con
curl (`scripts/`), que recibe por stdin lo que tiene que mandar. Solo usa la biblioteca estándar
y `serde_json`. Por qué en Rust y el diseño entero: docs/alarmas.md,
"En vivo" y "El repartidor".

```
cayi-notify run   [--routes /etc/cayi-notify/routes.json]   # siempre encendido, cada 2 s
cayi-notify once  [--routes …]                              # un ciclo de Telegram y sale
cayi-notify check [--routes …]                              # comprueba sin mandar nada
```

`check` lee `routes.json` y mira el disco: que los scripts existan y se puedan ejecutar, que cada
`outbox/<source>/` se pueda listar y que en cada `state/<source>/` se pueda escribir (si no
está, mira dónde la creará, sin crear nada: lánzalo con el usuario del repartidor, `runuser -u
cayi-notify -- …`). Avisa, sin fallar, de una bandeja o una carpeta de marcas que aún no existen y
de un `source` con ruta para lo urgente y no para lo demás (o al revés): lo de la otra clase no se
entregará. `run` y `once` se niegan a arrancar si no pueden escribir en `state/<source>/`.

## Qué hace cada ciclo (cada 2 s, por sondeo, sin inotify)

0. **Poda** (al arrancar y una vez al día): borra de `state/<source>/` las marcas de un sobre
   que su productor ya podó. `state/` es solo del repartidor; nadie más escribe en él. Si la
   carpeta `outbox/<source>/` no está (una restauración a medias, un montaje que falta), no poda
   ni olvida nada: no se sabe qué sobres hay.
1. **Los "Got it".** Llama a `telegram.sh getUpdates` (solo `callback_query`, sin espera) cada
   ciclo mientras haya algo pendiente (un urgente sin confirmar, o un sobre que espera a
   Telegram), y cada 30 s si no. La respuesta es **entrada no fiable** (la escribe cualquiera que
   hable con el bot): solo vale una pulsación del `user_id` de `routes.json`, en el chat al que va
   lo urgente de su `source`, sobre un id **pendiente** (un urgente entregado sin `.acked` ni
   `.gaveup`). A esa le escribe `.acked`. **A toda pulsación de Cayi le contesta**
   (`answerCallbackQuery`), para que el botón deje de girar: "OK", "Already confirmed", "Too late"
   o "Nothing pending". Lo demás se descarta, pero avanza el offset (`state/telegram-offset`).
   - **El offset no se usa si tiene más de 6 días**: tras una semana sin actualizaciones,
     Telegram elige al azar el siguiente `update_id`, y uno guardado más alto confirmaría sin leer
     las pulsaciones nuevas. Entonces pide sin offset (Telegram da lo que no se confirmó; las
     marcas impiden contar dos veces una pulsación) y acepta el siguiente id aunque sea menor.
   - Una respuesta que no se puede leer (más de 4 MiB, no JSON) no avanza el offset: la
     siguiente se pide de una en una (`limit` 1) hasta que pase.
2. **La entrega.** Recorre `outbox/<source>/` de cada `source` con ruta, del sobre más viejo al
   más nuevo (por su mtime). Lo que no cumple el contrato ("El sobre", abajo) no se entrega y se
   dice una vez en el journal.
   - **Un sobre con `data.muted` no se entrega nunca** (`recovered` va en el resumen; `once`, en
     ninguno).
   - Uno que no es urgente se manda una vez, sin sonido (`disable_notification`).
   - Uno urgente suena y lleva un botón **"Got it"** (`callback_data` = `<source>/<id>`). Se
     repite cada 2 min hasta `.acked`, como mucho 15 envíos en 30 min; luego, `.gaveup`. El ritmo
     va con un reloj monótono: corregir la hora del servidor no lo para ni lo acaba.
   - **Un urgente que sonaba sin confirmar cuando el repartidor se paró** (R3-5): al volver,
     **sigue sonando** si aún no pasan 6 h desde su `ts` (Urg-1), con su ventana de 30 min y sus
     15 envíos desde cero (el siguiente, a los 2 min del último apuntado) y el "Got it" para
     pararlo. Si ya pasaron, se abandona y **se dice en el chat, sin sonido**: "Not confirmed
     before cayi-notify stopped, and now more than 6 h late: it no longer rings.", con su texto.
   - **Lo muy atrasado no suena.** La edad de un sobre se mide desde su `ts`, la hora del hecho
     (sin `ts`, desde su mtime, y se dice una vez). Un urgente suena si su primer envío llega con
     hasta `URGENT_MAX_DELAY` de retraso (Urg-1: 6 h, en `src/notifier.rs`; la misma constante
     que el vivo, y un test lo comprueba); más tarde, sale sin sonido, sin botón y sin repetirse.
   - **De varios urgentes pendientes del mismo grupo, suena solo el más reciente** (Urg-2: el
     repartidor estuvo parado y encuentra varios de una alarma). La regla: **un urgente sin enviar
     no suena si otro de su `(source, group)` con `ts` posterior ya salió con sonido**, esté
     confirmado, abandonado o sonando (se lleva en memoria y, al arrancar, sale de las marcas).
     Esos anteriores salen juntos en **un** mensaje sin sonido por ciclo, "N earlier urgent
     alerts, no sound:", de lo más reciente a lo más viejo y cortado a 4096 ("… and N older"), y
     quedan con `.gaveup` y `.sent` (en ese orden: si muere entre las dos, no suenan). Mientras el
     más reciente aún no ha salido (espera a Telegram), los anteriores esperan con él. Un sobre
     sin `group` va por su cuenta.
   - **Lo demasiado viejo no se entrega:** de los sobres con más de `max_age_s` sale, al final
     del ciclo, **un** mensaje sin sonido por chat, "N envelopes older than <max_age_s> not
     delivered", y solo cuando Telegram lo acepta llevan `.gaveup` con el motivo (si no sale, se
     vuelven a contar, también tras reiniciar). Así, perder `state/` no reenvía 90 días de avisos.
   - El texto va tal cual viene en el sobre (Txt-1), sin `parse_mode` y con
     `link_preview_options.is_disabled`. Más de 4096 unidades UTF-16 (como cuenta Telegram: un
     emoji son dos) se cortan con "…".
   - **Como mucho un mensaje por segundo y chat.** En un grupo (el chat de las alarmas lo es,
     Tg-2), Telegram admite además 20 por minuto; lo que pase de ahí lo frena su 429, y el
     repartidor espera los segundos que pide (con algo pendiente y más de un minuto, sin ping).
3. **Healthchecks**, como mucho una vez por minuto y **solo si no hay nada fallando**: Telegram
   aceptó `getUpdates` desde el último ping, el último `sendMessage` de cada chat con algo que
   mandar fue bien, cada bandeja se pudo listar, sus sobres y marcas leer, `state/` escribir, y
   ningún sobre llevaba algo con forma de dirección de wallet desde que arrancó (Priv-1, "El
   sobre"), y, si hay algo pendiente, Telegram no pide esperar más de un minuto (un 429 largo:
   lo pendiente no sale mientras dure).
   Mide "vivo y entregando", **nunca** "Cayi confirmó". Si calla, HealthchecksBot avisa por el
   otro camino.

**Al menos una vez:** la marca se escribe después de entregar. Si muere entre las dos, el sobre
se entrega otra vez; el id corto ya va al final del texto. Un sobre solo queda hecho cuando
Telegram contesta `ok: true`.

### Cuando algo falla

- **Un fallo del camino** (el script sale con error o tarda más de 45 s, la respuesta no es JSON,
  un 5xx de Telegram): es de todos los sobres, no de uno. Una sola espera, que empieza en 2 s y
  se dobla hasta 5 min, y **vuelve a cero en cuanto cualquier llamada a Telegram va bien**: el
  `getUpdates` de cada ciclo con algo pendiente hace de sonda, así que al volver la red lo
  pendiente sale en el ciclo siguiente. Si `getUpdates` va bien y `sendMessage` sigue fallando
  así, se reintenta cada ciclo, y el journal lo dice una vez.
- **Un "no" de Telegram al bot o al chat** (R3-4 = b: 401 el token, 403 el bot fuera del grupo,
  404, los 400 que hablan del chat y el grupo que pasó a supergrupo, `migrate_to_chat_id`): **no
  se abandona nada**. Lo de ese chat espera, con una espera que se dobla hasta 5 min, sin ping
  (Healthchecks avisa) y con una línea en el journal (`chat <id>: …`, con el id nuevo si migró:
  se cambia en `routes.json` y se reinicia). Al arreglarlo valen las reglas de siempre: un
  urgente suena si aún está en sus 6 h y lo de más de `max_age_s` no se entrega.
- **Un "no" de Telegram a un mensaje concreto** (otro 4xx que no es 429, como un texto que no
  quiere): es de ese sobre. Se reintenta con su espera durante 30 min y luego `.gaveup`, con el
  motivo dentro del archivo y una línea en el journal. Igual con el mensaje de los anteriores
  (Urg-2); el aviso de lo demasiado viejo, que es texto nuestro, se abandona al primer "no".
- **Una marca que no se puede escribir** (permisos, disco lleno): vale igual en memoria (el
  ritmo, el tope y el "Got it" siguen funcionando) y se reintenta cada ciclo hasta que se pueda.
- **Una bandeja que no se puede listar, o un sobre o sus marcas que no se pueden leer:** se dice
  al empezar y al acabar, no cada 2 s, y se reintenta.
- Mientras pase cualquiera de estas cosas, no hay ping.

## El correo

Un canal más, **en su propio hilo** (`src/mailer.rs`), que no comparte nada con el de Telegram: lee
la bandeja por su cuenta y tiene sus marcas, sus esperas y su estado. Un correo que falla, se cuelga
(hasta 45 s por intento) o se rompe por un error interno no retrasa, calla ni repite un aviso de
Telegram, y al revés; lo atan `an_email_that_hangs_does_not_delay_telegram_and_the_other_way` y
`an_error_inside_the_thread_stays_there`. Por eso el binario no lleva `panic = "abort"`. Sin
cuenta (la credencial `email` vacía), o sin ningún `"email": true` en `routes.json`, el hilo no
arranca y el journal lo dice (`email: off: …`).

- **Qué va:** cada sobre que no esté silenciado, urgente o no, **una vez**: ni se repite cada 2 min ni
  lo para el "Got it". No mira si Telegram lo entregó.
- **Solo sale `text_pub`**, el texto que el productor escribe para el correo, sin importes ni direcciones
  (docs/live.md, Priv-1). Su primera línea es el asunto y entero, el cuerpo. Un
  sobre sin él no va al correo; se dice una vez. `text` y `data` no salen nunca por aquí. Los
  caracteres que no se ven o que dan la vuelta al texto se quitan: lo que se ve es lo que hay.
- **Para filtrarlo:** el asunto es `[CCF] <source> · URGENT · <línea>` en lo urgente y `[CCF] <source> ·
  <línea>` en lo demás, y lleva `List-Id: <<source>.cayicriptoforge.invalid>` (en Gmail,
  `list:alarms.cayicriptoforge.invalid`). Un urgente con más de 6 h de retraso sale sin `URGENT`.
- **Al encenderlo no manda lo de antes:** solo lo que se escriba desde entonces. Apagarlo y volver a
  encenderlo empieza otra vez; reiniciar, no. Y nada de más de `max_age_s`.
- **El límite de Gmail** (unos 500 al día; pasarse bloquea la cuenta), contando los de las últimas 24 h,
  también los que no aceptó y tras reiniciar: desde 400, lo que no es urgente va en un correo por hora ("N alerts not mailed
  one by one… see Telegram"); desde 480, lo urgente también; con 495 no sale nada. Cada paso se dice
  una vez en el journal.
- **Al menos una vez:** la marca se escribe después de mandarlo. Uno repetido lleva el mismo
  `Message-ID`.

Cuando falla:

| qué | qué hace |
|---|---|
| la red, el servidor caído, un 4xx antes de darle el mensaje | espera de 2 s a 5 min, para todos; nada se abandona |
| la cuenta (el 535), el remitente, el destinatario o su TLS | espera de 1 a 30 min, para todos; nada se abandona. Insistir con una contraseña mala bloquea la cuenta |
| el límite diario del proveedor (`5.4.5`) | igual |
| un 4xx a un mensaje ya dado | es de ese mensaje: espera él solo, de 1 min a 2 h, y se abandona a las 24 h (`max_age_s`) |
| un "no" a un mensaje ya dado, o cortado sin respuesta | igual, pero a los 30 min se abandona (`.mailgaveup`). Uno cortado pudo llegar: repetirlo más llenaría el buzón |

Lo que aún no se ha intentado va siempre delante: un correo atascado nunca adelanta a un aviso nuevo.

**Si lleva más de una hora sin funcionar, se dice en Telegram**, sin sonido, una vez, y cuando no haya
ningún aviso pendiente: una hora sin que se acepte ninguno y, todo ese rato, fallando el canal o con tres
mensajes atascados o más. "Works again", solo tras uno aceptado y si ya no va mal. Uno o dos atascados
no se dicen en el chat: salen en `status` (`email: 1 stuck, …`). **El ping de Healthchecks no mira el correo**: es de
Telegram, y un correo caído taparía un fallo del canal que despierta.

## Memoria

Lo que guarda el repartidor crece con la bandeja: de cada sobre ya hecho (entregado, silenciado,
abandonado) su `source` y su id, y en cada ciclo la lista de lo que hay en `outbox/<source>/`. El
primer ciclo tras arrancar lee todos los sobres, en dos pasadas: de uno silenciado no se queda más
que su id, y de los demás solo el grupo, la hora y el id de los urgentes que aún pueden sonar.
Medido con el binario de verdad y 130 000 sobres silenciados (90 días de una alarma `while` de 1m;
sonda G del revisor 4, ronda 4): **47 MiB de pico** en el primer ciclo y **20 MiB** en marcha, es
decir, unos 380 bytes por sobre en el pico y unos 160 después; el primer ping, a los 12,6 s. Con
2 000 sobres, 1 MiB. Antes de las dos pasadas el pico era de 63 MiB. Su unidad le da `MemoryHigh=128M`
y `MemoryMax=192M`: caben unos 300 000 sobres (extrapolado) antes de que el núcleo lo frene.

El correo solo recuerda los sobres de las últimas `max_age_s` y no lista la bandeja si no ha cambiado:
con 130 000 sobres viejos, el mismo pico (48 MiB) con él y sin él (2026-12-27).

## El sobre

El contrato entre cada productor y el repartidor. Un productor nuevo (la incubación en Rust, las
noticias) solo necesita esto:

- **Dónde:** `outbox/<source>/<id>.json`, un archivo por sobre. `source`, de 1 a 24 caracteres
  `[a-z0-9_-]` empezando por una letra; `id`, de 1 a 39 `[A-Za-z0-9_-]` (con el `source`, cabe en
  los 64 bytes del `callback_data` de Telegram). Un archivo normal: ni symlink, ni FIFO, ni
  carpeta.
- **Cómo:** se escribe entero en una carpeta temporal del mismo sistema de archivos, con fsync, y
  se enlaza con `link()`, que falla si el id ya está: así el repartidor nunca ve uno a medias, y
  la dedupe la hace el sistema de archivos. **Nunca se reescribe:** uno malo se dice una vez y no
  se vuelve a mirar. Su mtime es cuándo se escribió: sin `ts`, su edad sale de ahí; no se toca.
- **Permisos:** legible por el grupo del repartidor (0640) en una carpeta que el grupo pueda
  listar (0750). Cada productor escribe solo en su `outbox/<source>/`.
- **Qué lleva:** un objeto JSON de 1 MiB como mucho:
  - `v`: 1.
  - `id` y `source`: los de su nombre y su carpeta.
  - `urgent`: `true` o `false`.
  - `ts` (recomendado): la hora del hecho, en ms desde 1970; para una alarma, el cierre de su
    vela; para un resumen o un hueco, cuando se escribió. De ahí sale si un urgente aún suena y
    si es demasiado viejo. Sin `ts`, se usa el mtime del archivo (y el journal lo dice). **Un
    `ts` de más de 5 min en el futuro no se cree** (en ns por error, o mal puesto): se dice una
    vez y se usa el mtime, sin pasar de ahora; si no, un sobre viejo sonaría como fresco y
    callaría a los de su grupo. Los 5 min cubren un reloj del servidor algo atrasado.
  - `group` (opcional): un texto de 1 a 128 bytes que dice de qué es (para una alarma, su
    `alarm_sha256`). De varios urgentes pendientes del mismo `(source, group)`, solo suena el
    más reciente por `ts`. Sin `group`, cada sobre va por su cuenta.
  - Un `ts` o un `group` mal formados (negativo, decimal, texto; vacío, número, más de 128
    bytes) **se ignoran y se dice una vez**: sin `ts`, el mtime; sin `group`, por su cuenta. Por
    un campo opcional no se pierde un aviso.
  - `text`: el mensaje, no vacío, tal cual (sin formato). Lo que pase de 4096 unidades UTF-16 se
    corta.
  - `text_pub` (opcional): el mismo aviso para el correo, sin importes ni direcciones (docs/live.md,
    Priv-1). Lo escribe el productor, que sabe qué es cada dato: precios del mercado, sí; importes de
    la cuenta, cantidades de BTC, la entrada sin redondear y los minutos de la hora, no: en su lugar,
    % y la hora con su día y la vela del marco. Sin él, el sobre no va al correo, y Telegram sigue igual.
  - `data`: un objeto, con lo que el productor quiera. El repartidor solo mira `data.muted`:
    ausente o `null`, se entrega; un texto no vacío (el motivo), no se entrega nunca; cualquier
    otra cosa (`false`, `""`, un número) es un sobre malo.
- **Nunca una dirección de wallet** (Priv-1, docs/live.md): ningún texto ni clave del sobre, a
  cualquier profundidad de `data` (también dentro de un texto que sea JSON), puede llevar `0x`
  seguido de 40 hex sin otro hex detrás, en mayúsculas o minúsculas, aunque lleve en medio caracteres
  que no se ven (en el chat se leería entera). Si lo lleva, **no sale**:
  `.gaveup` con el motivo, una línea `ERROR` en el journal (sin la dirección, solo sus 6 primeros
  caracteres) y **sin ping hasta reiniciar** el repartidor, para que alguien lo vea. Un hash de
  64 hex con `0x` y un id o un sha256 sin `0x` sí salen.
- **Qué no hace el repartidor:** no lo borra (lo poda su productor, a los 90 días; las marcas se
  van después) y no sabe nada de lo que hay en `data`.

## Los archivos

En la carpeta `spool` de `routes.json` (en el servidor, `/var/lib/cayi-alarms`):

```
outbox/<source>/<id>.json    los sobres, uno por archivo; los escribe cada productor con link()
state/<source>/<id>.sent     una línea por entrega, con su hora en ms (se ve con cat)
state/<source>/<id>.acked    Cayi pulsó "Got it" (su hora en ms)
state/<source>/<id>.gaveup   no se entregará más: su hora en ms y el motivo
state/<source>/<id>.mailed   salió por correo (su hora en ms), solo o en un resumen
state/<source>/<id>.mailgaveup  no saldrá por correo: su hora en ms y el motivo
state/email.json             el correo: desde cuándo va, los mandados en 24 h y si no funciona
state/telegram-offset        el siguiente update_id que se pide a Telegram y la hora (ms) de la
                             última actualización recibida
state/notify.lock            un solo repartidor por bandeja (flock)
```

Cada marca es un archivo propio escrito en el momento (`.sent` se reescribe entero, de forma
atómica, en cada entrega). `state/` es solo del repartidor y puede ser 0700 de su usuario: los
productores no lo leen ni lo podan.

## routes.json

```json
{
  "v": 1,
  "spool": "/var/lib/cayi-alarms",
  "telegram": {
    "script": "/opt/cayi-alarms/current/notify/telegram.sh",
    "user_id": 123456789,
    "chats": {"alarms": -1001234567890}
  },
  "healthcheck": "/opt/cayi-alarms/current/notify/healthcheck.sh",
  "email": "/opt/cayi-alarms/current/notify/email.sh",
  "routes": {
    "alarms": {"urgent": "alarms", "quiet": "alarms", "email": true},
    "incubation": {"urgent": "alarms", "quiet": "alarms"}
  }
}
```

`user_id` es el id numérico de la cuenta de Cayi; `chats`, el de cada chat por nombre. El de las
alarmas es un grupo (Tg-2: HealthchecksBot escribe en él), con un id negativo; un supergrupo
empieza por `-100`. Una ruta a `null` no se entrega, y **un urgente sin ruta urgente no cae a la
normal**. `max_age_s`, opcional, es la edad en segundos a partir de la cual un sobre no se
entrega (por defecto, 86 400, es decir 24 h: `MAX_AGE_S` de `src/routes.rs`); **no puede bajar
de 21 600 (6 h)**: lo que no se entrega tampoco suena, y anularía Urg-1. Una clave desconocida
es un error (`cayi-notify check` lo dice): una errata no debe dejar una ruta sin efecto. Sin
`healthcheck`, no hay ping. `"email": true` en un `source` lo manda también al correo (falta: no), con
el script de `email`; un `routes.json` de antes del correo sigue valiendo, y un error en lo del correo
lo dice `check` y deja sin correo, nunca sin Telegram.

## Los scripts y sus credenciales

- `scripts/telegram.sh sendMessage|getUpdates|answerCallbackQuery`: el cuerpo JSON por stdin, la
  respuesta de Telegram por stdout. El token lo lee **solo él**, de
  `$CREDENTIALS_DIRECTORY/telegram-token` (`LoadCredential=`), y nunca va en argv, en el entorno
  ni en un error: la URL llega a curl por `--config <(printf …)` (printf es un builtin de bash, sin
  proceso propio) y lo que curl dice por stderr sale con el token cambiado por `<token>`. Nunca
  `-v` ni `--write-out` con la URL, y siempre `-q` primero: curl no lee ningún `.curlrc`. Un token
  con otra forma que la de BotFather se rechaza sin enseñarlo.
- `scripts/healthcheck.sh`: lo mismo con `$CREDENTIALS_DIRECTORY/healthcheck-url`.
- `scripts/email.sh send|check|format`: manda por SMTP el mensaje que recibe por stdin (lo escribe
  `src/email.rs`, sin direcciones), solo entra en la cuenta, o solo mira que esté bien escrita. La
  cuenta es `$CREDENTIALS_DIRECTORY/email`, cinco líneas: `server=` (host:puerto), `user=`, `password=`,
  `from=` y `to=`. TLS siempre (`--ssl-reqd`): el 465 desde el principio, y los demás con STARTTLS; sin
  él o con un certificado que no vale, no llega a mandar la contraseña. **Ni la contraseña ni las
  direcciones salen del script** más que hacia el servidor: contesta una línea de códigos (`smtp=550
  status=5.1.1 data=0 curl=55`), porque lo que dicen curl y el servidor puede llevar la dirección.
- El repartidor les pasa solo `PATH`, `LANG` y `CREDENTIALS_DIRECTORY` de su entorno.

`tests/test_cayi_notify_scripts.py` lo comprueba con un token falso y un `curl` falso en el PATH:
el token no aparece en stdout, stderr, el argv ni el entorno de curl, ni en el argv o el entorno
de **ningún** proceso que se pueda leer en `/proc` mientras curl corre; y curl recibe `-q`,
`--proto =https` y nada de `-L`, `-k` ni `--insecure`. Lo mismo con la URL de Healthchecks. Y
`.gitleaks.toml` caza el token y la URL del ping estén donde estén (también dentro de una URL de
la API pegada en una receta). Las unidades de systemd, los usuarios y la instalación, en
docs/servidor.md, "Las alarmas" (`scripts/deploy-alarms.sh`).

`tests/test_cayi_notify_email.py` prueba `email.sh` con un curl de verdad y un SMTP falso con TLS
(`tests/smtp_fake.py`): el mensaje que llega, cada forma de fallar y, mientras curl corre, que nada de
la cuenta esté en el argv ni el entorno de ningún proceso. Pasa también con el curl de Debian 13
(8.14.1). Con Gmail de verdad, sin probar.

## Operarlo a mano, sin agente

Las rutas son las del servidor; cada orden, con el usuario que dice (lo fija la instalación).

- **Parar un urgente que no para**, si el botón no funciona: con el usuario del repartidor,
  `touch /var/lib/cayi-alarms/state/alarms/<id>.acked`. En el ciclo siguiente deja de repetirse.
  El `<id>` es el final del texto del aviso.
- **Ver lo pendiente:** los urgentes que suenan sin confirmar y lo que aún no salió.

  ```bash
  cd /var/lib/cayi-alarms
  for f in state/alarms/*.sent; do                       # urgentes entregados sin confirmar
    id=$(basename "$f" .sent)
    if [ ! -e "state/alarms/$id.acked" ] && [ ! -e "state/alarms/$id.gaveup" ] \
      && grep -q '"urgent":true' "outbox/alarms/$id.json"; then echo "ringing $id"; fi
  done
  for f in outbox/alarms/*.json; do                      # sobres que aún no salieron
    id=$(basename "$f" .json)
    [ -e "state/alarms/$id.sent" ] || [ -e "state/alarms/$id.gaveup" ] || echo "waiting $id"
  done
  ```

  Un urgente que salió tarde (sin sonido) también sale como `ringing`: el journal dice cuál.
  Y `cat state/alarms/<id>.gaveup` dice por qué se abandonó uno.
- **Probar la ruta sin esperar a una alarma:** con el usuario del productor, un sobre de prueba
  sin sonido, con `kind` `test` (`parity` lo salta). Llega en 2 s; su poda, a los 90 días, como
  los demás. Desde el PC, lo mismo hace `scripts/deploy-alarms.sh test`, que además espera a que
  salga y dice qué mirar.

  ```bash
  cd /var/lib/cayi-alarms && umask 027 && id=test$(date +%s)
  printf '{"v":1,"id":"%s","source":"alarms","urgent":false,"text":"test %s","data":{"kind":"test"}}\n' \
    "$id" "$id" > "live/tmp/$id.json"
  ln "live/tmp/$id.json" "outbox/alarms/$id.json" && rm "live/tmp/$id.json"
  ```

- **Volver a entregar algo abandonado** (`.gaveup`, por ejemplo tras un "no" de Telegram a un
  mensaje que ya se arregló): en marcha no vale, porque el sobre ya está en su memoria como
  hecho. Con el repartidor parado (`systemctl stop cayi-notify`), con su usuario,
  `rm state/alarms/<id>.gaveup state/alarms/<id>.sent` (el `.sent` también: si no, un urgente
  cuenta su ventana de 30 min desde aquel envío) y `systemctl start cayi-notify`. Sale con las
  reglas de siempre: un urgente suena si aún está en sus 6 h; sin sonido, si no; y nada que pase
  de `max_age_s`. El motivo del abandono, antes, con `cat`.
- **Sacar el `user_id` y el id del chat** (al instalar, con el repartidor parado, que si no se
  queda las actualizaciones): escribe `/start@<nombre del bot>` en el grupo y, con quien pueda
  leer la credencial del token, pide las actualizaciones. El cuerpo pide `allowed_updates:
  ["message"]`: sin él, Telegram usa el último que se le pidió, y el repartidor pide solo
  pulsaciones de botón (`callback_query`), así que no devolvería ningún mensaje. Lo lee el
  `python3` de Debian (el servidor no tiene `jq`). El repartidor lo vuelve a poner en su siguiente llamada. El token va a curl por un `--config` de
  una sustitución de proceso, como en `telegram.sh`: nunca en la línea de órdenes ni pegado en
  ningún sitio (gitleaks lo caza).

  ```bash
  curl -q -s --proto =https -H 'Content-Type: application/json' \
    -d '{"allowed_updates":["message"]}' \
    --config <(printf 'url = "https://api.telegram.org/bot%s/getUpdates"\n' \
    "$(sudo cat <ruta de la credencial del token>)") \
    | python3 -I -c 'import json, sys
  for u in json.load(sys.stdin)["result"]:
      if "message" in u: print("user_id", u["message"]["from"]["id"], "chat_id", u["message"]["chat"]["id"])'
  ```

- **Restaurar `state/` o la bandeja de una copia:** con el repartidor parado, y con `rsync -a` o
  `cp -a`, que conservan las fechas. La edad de un sobre sin `ts` sale de su mtime: una copia con
  la fecha de hoy lo haría fresco. Perder `state/` no reenvía nada más viejo que `max_age_s`.
- **Volver a mandar por correo** algo con `.mailgaveup`: con el repartidor parado, borra esa marca. Sale
  si aún no pasa de `max_age_s`.
- **Qué dice cada línea del journal** (`journalctl -u cayi-notify`; todas empiezan por
  `cayi-notify:`):

  | línea | qué pasó |
  |---|---|
  | `credentials: telegram-token (present), …` | arrancó: qué credenciales ve (sin enseñarlas) |
  | `delivering from <routes.json>` | arrancó |
  | `first cycle done` | su primer ciclo, que ya preguntó a Telegram: lo que falló, en las líneas de antes |
  | `<source>/<id>: sent (quiet)` | entregado sin sonido |
  | `<source>/<id>: sent (urgent, send N/15)` | sonó por N-ésima vez |
  | `<source>/<id>: sent (urgent but late: no sound, no button)` | urgente atrasado, sin sonar |
  | `<source>/<id>: acknowledged` | Cayi pulsó "Got it" |
  | `<source>/<id>: gave up: <motivo>` | no se entregará más; el motivo, también en `.gaveup` |
  | `<source>/<id>: not sent, Telegram refused it: <motivo>` | un "no" a ese mensaje; se reintenta hasta 30 min |
  | `<source>/<id>: not delivered, bad envelope: <motivo>` | no cumple el contrato |
  | `<source>/<id>: not delivered, no route for urgent\|quiet <source>` | sin ruta en `routes.json` |
  | `<source>/<nombre>: not delivered, not an envelope (…)` | algo en la bandeja que no es un sobre |
  | `told chat <id>: N envelopes older than <max_age_s> not delivered` | el aviso de lo demasiado viejo |
  | `<source>/<id>: gave up: sent without sound with the earlier urgent alerts of its group` | un urgente anterior al que suena (Urg-2) |
  | `<source>/<id>: no "ts", its age comes from its mtime` | un sobre sin `ts` (se dice una vez) |
  | `<source>/<id>: its "ts" is in the future, so its age comes from its mtime` | un `ts` de más de 5 min por delante |
  | `<source>/<id>: "ts" is not …` / `"group" is not …` | un opcional mal formado, ignorado |
  | `<source>/<id>: ERROR, not sent: it carries something shaped like a wallet address (0x12ab…)` | Priv-1: no sale y no hay ping hasta reiniciar |
  | `chat <id>: Telegram refuses the bot or the chat, …` / `chat <id>: works again` | un "no" al bot o al chat: todo lo suyo espera |
  | `<source>/<id>: gave up: no Got it before cayi-notify stopped, and more than 6 h late: told without sound` | R3-5 |
  | `Telegram: <método>: <error>` / `Telegram: works again` | el camino a Telegram cae / vuelve |
  | `Telegram asks to wait N s` | un 429 |
  | `getUpdates: <error>` / `getUpdates: works again` | Telegram rechaza `getUpdates` / vuelve |
  | `the <source> outbox: cannot list it: …` / `… works again` | la bandeja no se puede leer |
  | `<source>/<id>: cannot read it: …`, `<source>/<id> marks: cannot read them: …` | lo mismo, de un sobre |
  | `state/: cannot write …` / `state/: works again` | las marcas, solo en memoria / ya en disco |
  | `<source>: pruned N marks of envelopes that are gone` | la poda diaria |
  | `healthcheck: <error>` / `healthcheck: works again` | el ping no sale / vuelve |
  | `email: on for <source>` / `email: off: <por qué>` | arrancó con correo / sin él |
  | `email: the server takes the login` | entró en la cuenta (al arrancar), sin mandar nada |
  | `email: <source>/<id>: sent` / `email: <source>: sent a summary of N` | salió por correo, solo o en un resumen |
  | `email: <source>/<id>: not sent: <motivo>` / `… gave up: <motivo>` | el servidor no acepta ese correo, y se reintenta / se abandona |
  | `email: N stuck, the last one: <motivo>` / `email: 0 stuck` | cuántos correos no acepta el servidor / ya ninguno |
  | `email: not working: <motivo>` / `email: works again` | no sale ninguno / vuelve |
  | `email: N sent in 24 h: …` | cerca del límite diario, en él, o por debajo otra vez |
  | `email: an envelope of <source> has no "text_pub": …` | sin ese texto, no va al correo |
  | `email: N too old to mail, given up` | más de `max_age_s` sin poder salir |
  | `email: the clock was ahead when email was turned on: …` | el reloj iba adelantado al encenderlo y se corrigió: va desde ahora |
  | `email: stopped by an internal error (above); …` | un fallo nuestro: el hilo vuelve a los 5 min |
  | `another cayi-notify holds …/notify.lock` | ya hay uno con esa bandeja: no arranca |
  | `cannot write in …/state/<source>` | sin permiso en `state/`: no arranca |

## Lo que falta probar con el bot de verdad (paso de la mecánica)

Sale de la documentación de Telegram, sin probar contra él:

- **El offset tras una semana:** pulsar "Got it", esperar más de 7 días sin ninguna pulsación,
  provocar un urgente y pulsar otra vez. Tiene que quedar `.acked` y el journal, sin errores de
  `getUpdates`.
- El corte de 4096 en unidades UTF-16 (un texto con muchos emojis llega cortado, sin un 400).
- Los 20 mensajes por minuto del grupo: con más avisos, llega el 429 y el repartidor espera.
- Un grupo que pasa a supergrupo: nada se abandona, el journal trae el id nuevo (`chat <id>: …`) y,
  cambiado en `routes.json`, lo pendiente sale.
- La receta de sacar el `user_id` y el chat con `allowed_updates: ["message"]` tras haber corrido
  el repartidor.

## Construirlo: solo con Nix

```bash
nix build .#cayi-notify          # desde la raíz del repo; el binario, en result/bin/cayi-notify
```

- **Se compila solo en el sandbox de Nix** (`flake.nix`, `packages.<system>.cayi-notify`), sin
  red ni `$HOME`, para que ningún `build.rs` de una crate corra con el usuario de Cayi. Nada de
  cargo ni rust-analyzer en el devShell, y **nunca** `cargo build`, `check`, `test` ni `run` fuera
  de Nix. Los tests de Rust y `cargo fmt --check` corren en el `checkPhase`; `scripts/check.sh`
  hace este `nix build` y **se niega si `nix config show sandbox` no dice `true`** (con el
  sandbox apagado o `relaxed`, el `build.rs` correría con red). Sin `nix`, lo dice y se lo salta.
- El flake solo ve lo que git conoce: **un archivo nuevo de `src/` sin `git add` no existe para
  `nix build`**: falla como si no estuviera.
- Con el store vacío, el primer build baja el toolchain y las crates de cache.nixos.org (cada
  crate con su sha256): esa vez, la puerta no es sin red.
- **Sale estático** (`pkgsStatic`, musl, `x86_64-unknown-linux-musl`), porque corre en un Debian
  sin Nix: `file result/bin/cayi-notify` dice `static-pie linked` y `ldd` dice que no es dinámico.
  `file` dice también "not stripped": el `strip` de Cargo no surtía efecto con este build (lo
  medimos), así que no se pone; Nix le quita la información de depuración.
- Las crates salen de `Cargo.lock`, cada una con su checksum (`cargoLock.lockFile`); también se
  descargan las que solo entran por `cfg(any())`, que nunca se compilan.

## Dependencias

`serde_json` con sus features por defecto, **sin `raw_value`** ni ninguna otra, y solo
`serde_json::Value` (sin `derive`). Se compilan 5 crates: `serde_json`, `serde_core`, `itoa`,
`memchr` y `zmij`. `Cargo.lock` tiene 11 de crates.io: además, `serde`, `serde_derive`,
`proc-macro2`, `quote`, `syn` y `unicode-ident`, que entran por `cfg(any())` (siempre falso):
se descargan y se fechan, pero no se compilan. El examen de cada una (publicadores, `build.rs`,
`unsafe`, avisos) está en el examen de crates de la ronda 4 del carril de alarmas.

**Las features no se ven en el lock** (`raw_value` no añade ninguna crate), así que
`scripts/cargo_lock_age.py` exige que cada dependencia de `Cargo.toml` sea una versión exacta en
texto (`"=x.y.z"`), sin tabla: una línea con `features = ["raw_value"]` no pasaría la puerta.

**`serde_json` 1.0.157**, la del diseño (§4, condición 1), con su examen hecho: el lock se cerró
primero con la 1.0.154 porque la 1.0.157 aún no tenía 7 días, y se subió el 2026-12-17 con la
receta de abajo (solo cambió `serde_json` en el lock; checksum `debc07d7…`, el del examen). La
1.0.157 corrige tres avisos que, con solo `Value`, ya no nos afectaban:

- **RUSTSEC-2026-0649** (un `RawValue` construido desde un `Map` sin validar) y
  **RUSTSEC-2026-0650** (desbordar la pila al parsear `Value` de entrada no fiable): los dos
  necesitan la feature `raw_value`; sin ella, el tipo `RawValue` no existe y la clave
  `"$serde_json::private::RawValue"` es una clave normal (leído en `src/value/de.rs` de la
  1.0.154: la rama está detrás de `#[cfg(feature = "raw_value")]`).
- **RUSTSEC-2026-0659** (comportamiento indefinido al deserializar un mapa **tipado** con claves
  `bool`): solo con deserialización tipada (`HashMap<bool, _>`), que aquí no hay.

Con la 1.0.157, el primer binario que llegue al servidor no lleva avisos abiertos (`cargo audit`
los habría marcado igual con la 1.0.154: no sabe de features). El anidamiento lo limita
serde_json (128 niveles, sin `unbounded_depth`), y el repartidor no lee más de 4 MiB de un script
ni de 1 MiB de un sobre.

### Subir una crate (o cambiar Cargo.lock)

1. **Examen** de la versión nueva y de lo que arrastre (mantenimiento, publicadores, licencia,
   avisos, `build.rs`, proc-macros, `unsafe`), antes de tocar nada.
2. **7 días** desde su publicación; lo comprueba `scripts/cargo_lock_age.py`.
3. **`--precise`**, con cargo de nixpkgs y un `CARGO_HOME` temporal que se borra después (solo
   resuelve, no compila). En una subshell, para que `CARGO_HOME` no quede apuntando a una carpeta
   borrada:

   ```bash
   cd server/cayi-notify
   (export CARGO_HOME=$(mktemp -d) && trap 'rm -rf "$CARGO_HOME"' EXIT &&
     nix shell --inputs-from ../.. nixpkgs#cargo -c cargo update -p <crate> --precise <versión>)
   ```

   cargo sube por su cuenta lo que pueda: comprueba con el diff que solo cambia lo previsto
   (`serde` fija `serde_core` a su misma versión; bajar `serde` arrastra a las dos).
4. **Fechas**: `python scripts/cargo_lock_age.py --record server/cayi-notify` (con red) reescribe
   `crates-age.toml` desde crates.io y se niega si el checksum no es el del lock o la versión está
   retirada.
5. **Quien revisa** lee el diff de `Cargo.lock` y `crates-age.toml` con una lista escrita de cada
   paquete: **nombre exacto** (el typosquat `proc-macro1` imitaba a `proc-macro2`), `source`
   `registry+https://github.com/rust-lang/crates.io-index`, versión y checksum. A mano: el
   checksum ya lo contrastó `--record` con crates.io; queda leer cada nombre contra la lista de
   "Dependencias" (y el examen) y mirar que cada `source` es ese texto exacto. La fecha de una,
   con `curl -s https://crates.io/api/v1/crates/<nombre>/<versión> | jq .version.created_at`.
6. `nix build .#cayi-notify` y `check.sh` en verde, y el commit.
