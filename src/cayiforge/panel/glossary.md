# Cayiglosario

El cuaderno de conceptos aprendidos construyendo el proyecto. Una entrada por concepto: qué es,
por qué importa aquí y dónde vive en el código. Añade entradas cuando aparezca algo nuevo; si una
deja de aplicarse, bórrala.

## Datos

- **Sesgo de anticipación (look-ahead bias).** El backtest usa información que en la realidad aún
  no existía. Aquí aparecía porque las velas venían marcadas con su hora de apertura: la estrategia
  "veía" el cierre una vela antes. Hace que una estrategia mala parezca buena. Se corrige marcando
  cada vela al cierre, en un único sitio: `candles_to_bars` en `src/cayiforge/data/bars.py`.
- **Agregar en vez de descargar.** De las velas de 1 minuto salen exactas las de 5m…1d. Una sola
  fuente de verdad evita copias que no cuadran entre sí. `resample` en `bars.py`; las de 1w, de
  las de 1d y solo en el panel (`weekly` en `panel/chart.py`).
- **Checksum.** Huella de un archivo que publica quien lo sirve. Si la del archivo descargado no
  coincide, está corrupto o ha cambiado. `verify` en `src/cayiforge/data/binance.py`. Guardado
  junto al archivo, es su **huella fija**, como un lockfile: si el que se publica hoy es otro, el
  archivo se ha republicado y la ingesta no lo pisa (datos.md, "Huella fija").
- **Testigo.** Una segunda versión de los mismos datos, hecha por otro camino, con la que cuadrar
  la primera: si no coinciden, una de las dos está mal, pero no dice cuál. Aquí, el 1m de Binance
  agregado frente a su 1h y su 1d. `src/cayiforge/data/witness.py` (datos.md, "El testigo").
- **Huellas en el repo (lockfile de datos).** La huella de cada archivo descargado, guardada en git
  y no solo junto al archivo: sobrevive a perder el disco, y el mismo commit da los mismos datos en
  cualquier máquina. `binance-state/pins.txt`, con el formato de `sha256sum` (datos.md, "Lo que la
  ingesta resuelve sola").
- **Republicación.** Que la fuente vuelva a publicar, con otro contenido o solo recomprimido, un
  archivo que ya tenías. Se compara por clave (marca de tiempo, `id`), no por posición, y solo se
  acepta si una segunda fuente lo confirma; el viejo se guarda siempre. `republished.py`.
- **Segunda fuente independiente.** Lo que deja a un programa decidir solo sin abrir una brecha:
  dos caminos distintos que coinciden (los trades y las velas de Binance, su API y sus zips). Si
  solo hay uno, para y pregunta. `corrections.py`.
- **Expediente (de una parada).** Un archivo que cuenta él solo por qué paró algo: la evidencia
  con cifras, las opciones y el comando exacto de cada una, en texto y en JSON, para una persona,
  una pantalla o un asistente. `data/raw/binance-stops/`, `resolve.py`.
- **Tope (de un proceso automático).** Un límite que hace parar aunque todo cuadre: más de N
  republicaciones en una semana, más de N MB que bajar. Protege de un evento en masa que se
  resolvería solo sin que nadie lo viera. `corrections.Limits`.
- **Proxy de datos.** Usar un mercado parecido (Binance BTCUSDT) para investigar porque tiene más
  historia, y validar al final en el mercado real (Hyperliquid). Sirve para la señal; los costes
  tienen que ser los del mercado real.
- **Hueco honesto.** Si la fuente no publica un día, no se rellena inventando: un hueco conocido es
  mejor que un dato falso. datos.md.
- **Minuto reconstruido.** Un minuto del 1m de Hyperliquid que no se grabó y se rehízo con trades
  de otra fuente (CryptoHFTData). No es un hueco: ahí hay vela, y cada 5m que forman cuadra exacta
  con la oficial, aunque el camino de dentro no se puede comprobar. Por eso, en la incubación
  cuenta como hueco (backtest.md, Incubación). El panel lo marca con un fondo
  más oscuro detrás de las velas (en 5m y mayores, solo si el run ejecuta en 1m); el hueco, con
  una raya gris discontinua. `src/cayiforge/data/reconstruct.py`; en el panel,
  `reconstructedCandles` en `web/src/shown.ts`.
- **Hueco de 1m en la incubación.** Donde falta el 1m, la incubación no se inventa el camino del
  precio: ejecuta con la vela más fina que quepa entera en el hueco (5m, 15m… suponiendo dentro
  de ella lo de cualquier barra, "Fills dentro de la vela") o, en un cierre de la estrategia que ninguna cubre, con el precio de ese cierre
  y nada más. El minuto sigue contando como hueco. `runner.fill_gaps`;
  backtest.md, Incubación.
- **Sin veredicto (`void`).** Lo que da una incubación que no suspende pero, al acabar, tiene
  más huecos que su tope sellado (`max_gap_minutes`, el 2 % de sus minutos; antes de acabar, el
  panel solo avisa): no aprueba ni suspende, y esa congelada ya no puede aprobar nunca. No es "anulada": la prueba cuenta igual. Un suspenso pesa
  más. `freeze.gap_rule`; backtest.md, Incubación.
- **Reintento (segundo intento).** Una prueba se congela y se incuba una sola vez; otra más,
  solo si la anterior no llegó a arrancar o si acabó sin veredicto por huecos (`void`: falló el
  grabador, no la estrategia). Tras un suspenso, o abandonada a mitad, no: sería volver a tirar
  el dado. La congelada nueva lleva sellado dentro el intento anterior con cómo iba, e `incubate`
  lo dice lo primero ("2nd attempt · …"). `backtest/attempts.py`; backtest.md,
  "El reintento: Inc-10".
- **Grabar lo que la fuente no guarda.** Hyperliquid solo sirve sus 5000 últimas velas (en 1m,
  3,5 días): lo que no grabamos antes se pierde. Lo graba un servidor cada 4 horas, y
  `scripts/record-hyperliquid.sh --pull` se lo trae al PC cada semana; el panel avisa si lo del
  PC tiene más de 7 días. datos.md, "Grabación de Hyperliquid".

## Escribir sin perder nada

- **Escritura atómica.** Escribir lo nuevo aparte y sustituir lo viejo de golpe (rename): un corte
  deja la versión vieja o la nueva, nunca una a medias. Importa porque la historia de Hyperliquid
  que sale de la ventana de la API no se recupera. `replace_series` en `src/cayiforge/data/catalog.py`;
  también `write` en `src/cayiforge/panel/shelves.py`, para los espacios de trabajo.
- **fsync.** El sistema guarda lo escrito un rato en memoria antes de pasarlo al disco; `fsync`
  obliga a pasarlo ya. Sin él, la escritura atómica protege contra un programa que se corta pero no
  contra un apagón. `fsync` en `catalog.py`.
- **Lock (candado).** Impide que dos procesos escriban lo mismo a la vez y se pisen. `locked` en
  `catalog.py`.
- **Idempotencia.** Ejecutar algo dos veces deja el mismo resultado que una: la ingesta no duplica.
- **"Cambiado en otro sitio" (If-Match y 412).** Al leer algo, el panel apunta su huella (un hash
  del contenido, no la fecha); al guardar la manda, y si ya no es la de lo guardado, otro lo
  cambió entretanto: el servidor no escribe y responde 412, y se decide (pisar, recargar o nada) en
  vez de perder lo del otro en silencio. Los espacios en `shelves.py`; los dibujos, uno a uno
  ("mezcla por dibujo"), en `src/cayiforge/panel/drawings.py`.

## Trading con margen

- **Nocional, margen y equity.** Nocional: tamaño total de la posición, prestado incluido. Margen:
  tu dinero bloqueado como garantía. Equity: lo que vale tu cuenta. La rentabilidad se mide sobre la
  equity, nunca sobre el nocional. Apalancamiento efectivo = nocional / equity.
- **Margen inicial y margen libre.** Abrir pide nocional / apalancamiento, y Hyperliquid solo
  acepta la orden si cabe en lo que la cuenta tiene libre; si no, la rechaza entera. Reducir no
  pide margen. `fits` en `src/cayiforge/backtest/margin.py`; docs/backtest.md, "El margen al abrir".
- **Colchón de envío.** En live una orden "a mercado" sale como límite un 0,5 % peor que el mejor
  precio, y el margen se comprueba a ese precio: quien use todo su apalancamiento compra un 0,5 %
  menos. `market_price` en `backtest/margin.py`; `venue.market_buffer_bps` en la config.
- **Giro (dar la vuelta).** Pasar de largo a corto, o al revés, son dos órdenes: cerrar y entrar.
  Hyperliquid comprueba la segunda con la cuenta que deja la primera, con su comisión ya pagada:
  quien use todo su apalancamiento tiene que calcular la entrada después del cierre, o no cabe.
  `on_position_closed` en `src/cayiforge/strategies/sma_cross.py`; docs/backtest.md, "El margen al
  abrir".
- **Regla medida, indicio y supuesto pesimista.** Lo comprobado al céntimo en el exchange es una
  regla; lo que apunta en una dirección sin prueba exacta, un indicio; lo que no se sabe se supone
  del lado peor, con nombre, para cambiarlo al medirlo. Cuando algo está medido, lo exacto manda:
  el pesimismo es para la duda (Cayi, 2026-11-25: "b, exacto es mejor que pesimista"; por eso se
  retiró `entries_over_leverage`, que contaba entradas que Hyperliquid acepta). Tabla de "El
  margen al abrir".
- **Cross e isolated.** En cross toda la cuenta sostiene las posiciones; en isolated cada posición
  solo tiene el margen que le asignas: se liquida antes, pero solo pierde ese margen.
- **Cerrar una parte en isolated.** Lo que ganas o pierdes con ella va a tu saldo; el resto se queda
  con su parte del margen, menos su parte de la comisión, y su precio de liquidación casi no se mueve
  (medido en Hyperliquid). Si una sola orden le da la vuelta, la posición nueva empieza con su margen
  inicial entero y la comisión sale de tu saldo (visto en 25 de 44). `margin.fill`; docs/backtest.md,
  "Margen".
- **Margen de mantenimiento y liquidación.** En BTC (Hyperliquid) es el 1,25 % del nocional: por
  debajo, te liquidan. `liquidate` en `src/cayiforge/backtest/venue.py`.
- **El camino a la liquidación.** Antes de llegar a tu precio de liquidación, el precio pasa por
  tus órdenes límite que amplían la posición: se llenan primero, y cada una mete su margen (en
  isolated aleja la liquidación; en cross la acerca). Las de más allá no se llenan nunca: ya no
  hay posición. `walk` en `venue.py`; docs/backtest.md, "Cómo se simula Hyperliquid".
- **Peor precio de la vela.** El mínimo si vas largo, el máximo si vas corto: lo más cerca que
  pudo estar la liquidación dentro de la vela, aunque cierre lejos. El simulador liquida mirándolo,
  y la distancia a la liquidación también (`liquidation_distance_worst`); `record_adverse` en
  `venue.py`.
- **Backstop.** Si el precio cae tan rápido que la equity baja de 2/3 del mantenimiento, Hyperliquid
  se queda con todo. El simulador lo modela pesimista: equity a 0.
- **Funding.** Pago periódico entre largos y cortos de un perpetuo. Hyperliquid cobra cada hora y,
  de media, 1,93 veces lo de Binance (2023–2026). `pay_funding` en `venue.py`.
- **Maker y taker.** Taker: tu orden cruza y se lleva liquidez del libro (paga más, 0,045 %).
  Maker: tu orden espera en el libro y otro la cruza (paga menos, 0,015 %). Una límite
  **post-only** solo puede ser maker: si cruzaría al llegar, se rechaza. Una **IOC** es lo
  contrario: se llena al llegar o se cancela, nunca espera. En el backtest, la límite que cruza
  cuesta lo mismo que una a mercado. `crosses` en `venue.py`.
- **Grid.** Órdenes límite escalonadas en niveles fijos: compra abajo, vende arriba, y cada fill
  pone la contraria en el nivel de al lado. Gana con el vaivén dentro del rango y sufre si el
  precio se va de él. Sin rango fijo, lo saca de los `range_days` días previos, y sin ellos
  enteros no arranca (Inc-7 = b). `src/cayiforge/strategies/grid_neutral.py`.
- **Grid profit e Inventory PnL.** Grid profit: lo que cobran los ciclos (cada compra con la venta
  del nivel vecino, paso × cantidad menos comisiones). Inventory PnL: lo que hacen las monedas sin
  pareja hasta que las cierra el stop o el fin de datos. Los ciclos pueden ganar mientras el
  inventario pierde más. No es el "Unrealized PnL" de Hyperliquid, que es lo no cerrado de la
  posición neta. `src/cayiforge/backtest/grid_pnl.py`.
- **Forfeit de la liquidación.** Lo que la liquidación se queda o devuelve además de cerrar la
  posición a su precio. Su signo dice qué pasó, no quién liquidó: positivo, se quedó lo que
  quedaba del margen (la backstop); negativo, a ese precio la pérdida pasaba del margen y se
  devuelve el exceso, porque en isolated no se pierde más que el margen (una vela que abre con
  hueco, también en backstop); 0, la de mercado, que no se queda nada más. Va dentro de
  Liquidation loss y no tiene fila en las tablas: el panel de trades lo enseña aparte, con ese
  signo, y se resta de las filas liquidadas, no de todas (filas liquidadas − forfeit =
  Liquidation loss; restar uno negativo suma). Dónde verlo: arriba de la ficha del Run, en la
  línea roja de la liquidación ("margin left not returned", "loss capped at the margin" o "no
  margin taken beyond the closed rows"), con un enlace a Trades › Unpaired lots.
  `liquidation_forfeit` en `src/cayiforge/backtest/grid_pnl.py`.
- **Round trips y Unpaired lots.** Las dos tablas de un grid en el panel de trades. Round trips:
  cada ciclo, una compra con la venta del nivel vecino (o al revés); juntos hacen el Grid profit.
  Unpaired lots: los lotes que no encontraron pareja y cerró el stop, el fin de datos o la
  liquidación, o siguen abiertos; hacen el Inventory PnL y la Liquidation loss. "Unpaired" es el
  nombre de OKX (Cayi, 2026-11-23); "open lots" engañaba, porque casi ninguno sigue abierto.
  `web/src/tradesmodel.ts`.
- **Cierre por fin de datos.** Al acabar los datos del backtest, la estrategia cierra lo abierto a
  mercado, como MetaTrader o NinjaTrader al final de un test: no es una señal suya, aunque en el
  gráfico parece una. En un grid, `/chart` lo marca (`end` en sus `events`) con la misma regla que
  la columna Exit kind de la tabla, para que gráfico y tabla nunca se contradigan; fuera de los
  grids no se distingue. `src/cayiforge/panel/events.py`; la regla, `non_grid_exit` en
  `src/cayiforge/backtest/grid_pnl.py`.
- **Position history.** La tabla de trades de un run sin grid: cada posición de plano a plano
  (abrir y volver a cero), con su funding, comisiones, deslizamiento y MAE/MFE. El nombre es el de
  Binance (Cayi, 2026-11-23): en Hyperliquid, "Positions" son las abiertas. Sale de
  `trades.parquet` (el positions report de Nautilus). `web/src/tradesmodel.ts`.
- **Por qué no se suman las filas.** En el panel de trades, los totales los da el servidor y nunca
  la suma de la columna: la de los lotes liquidados no da la Liquidation loss (le falta el
  forfeit, que no tiene fila), una posición abierta no lleva su no realizado, y si el reparto no
  cuadra una suma taparía el fallo con un número. Como un ticket cuyas líneas no suman el total:
  se enseñan las líneas, con un aviso, y el total dice "not available". Con un filtro, la suma de
  lo que se ve va aparte ("Filtered net PnL"), y si el reparto no cuadra tampoco da cifra.
  `totalsOf` en `web/src/tradesmodel.ts`.
- **FILO ambiguo.** FILO (el último que entra es el primero que sale) es como empareja el grid de
  futuros de Binance. Si en una misma vela hubo compras y ventas, no se sabe en qué orden se
  llenaron, y con FILO la cifra puede depender de ello: se calcula de las dos formas y, si no
  coinciden, la ficha dice "ambiguous" con las dos. `in_order` en
  `src/cayiforge/backtest/grid_pnl.py`.
- **Referencia de hold.** Lo que habría dado comprar el mismo perp con toda la equity (1x) al
  empezar y mantenerlo en 1x: cada pago de funding se paga vendiendo un poco de BTC, no con una
  deuda en USDC que lo iría apalancando (hold kept at 1x). Por eso nunca baja de cero ni se liquida.
  La vara más simple: una estrategia que no la bate no compensa su riesgo. Price return es lo que
  hizo BTC al contado; la diferencia, el funding. Para un grid neutral no es la natural (no quiere
  ir largo). Sin alfa ni beta: en lo que vende volatilidad, la recta fabrica un alfa falso (Lo,
  2001). `src/cayiforge/backtest/hold_ref.py`.
- **MAE (máxima excursión adversa).** Lo peor que llegó a ir una operación antes de cerrarse: su
  PnL no realizado más negativo, al peor precio de cada vela. Mide cuánto aguantó en contra; en un
  grid o una martingala que promedian, cuenta la posición entera que había en cada momento.
  Columnas `mae` y `mae_return` de `trades.parquet` (`record_adverse` en `venue.py`).
- **MFE (máxima excursión favorable).** Lo mejor que llegó a ir antes de cerrarse: el PnL no
  realizado más positivo, contando solo los precios que la posición vio seguro (cada fill lo es).
  Si es mucho mayor que lo ganado al final, la salida devolvió beneficio. Al revés no es un fallo:
  un grid con muchas salidas parciales puede realizar más que su MFE, porque cada una cobra por
  separado y la MFE mira un solo instante. Columnas `mfe` y `mfe_return` de `trades.parquet`
  (`charge_slippage` y `check_liquidation` en `venue.py`).
- **Comisiones y rotación.** Una estrategia que opera mucho paga mucho: el cruce de medias de
  prueba ganó +2 431 por precio y pagó 9 032 en comisiones. Los grids operan muchísimo.
- **Interés abierto (open interest, OI).** Cuántos contratos hay abiertos. Cada uno tiene un largo
  y un corto, y el OI cuenta uno: si sube 10 BTC, se abrieron 10 de largos y 10 de cortos. Binance
  lo publica cada 5 min (`metrics`). `src/cayiforge/liqmap/sources.py`.
- **Mapa de liquidaciones (≈ model).** El de Coinglass y los demás es una estimación: reparte el OI
  nuevo entre apalancamientos supuestos, calcula a qué precio liquidaría cada parte y lo pinta. No
  son órdenes de nadie. `src/cayiforge/liqmap/model.py`; liquidaciones.md.
- **Por qué esos mapas "aciertan siempre".** El precio toca casi siempre los niveles cercanos, y al
  borrarlos parece que los buscaba; el nuestro no le gana ni a "más lejos del precio, más
  liquidaciones". `src/cayiforge/liqmap/validate.py`.

## Backtest

- **Run.** Una ejecución del backtest: una estrategia, con unos parámetros, sobre unos datos. Se
  guarda entera en su carpeta de `runs/` (config, equity, fills, métricas y el commit del código)
  para poder mirarla, compararla y repetirla. backtest.md.
- **Diff.** Las diferencias entre dos versiones de unos archivos, línea a línea. Cada run guarda en
  `git.diff` los cambios sin commitear del código al lanzarlo, para poder recuperarlo; el panel
  avisa en la ficha si tocaban el simulador. panel.md.
- **Sin seguimiento (untracked).** Un archivo que git no sigue: nunca se añadió con `git add`, así
  que no está en ningún commit ni en ningún diff. De un run solo se guarda su nombre; si era del
  simulador, la ficha avisa en rojo de que el run no se puede repetir. panel.md.
- **Fills dentro de la vela.** Una vela no dice si tocó antes su máximo o su mínimo: se simula
  en 1m y, en la duda, se supone lo peor.
- **Los dos caminos de una vela.** Subiendo primero se llenan antes las ventas; bajando
  primero, las compras. No da igual: en cross, una venta que reduce un largo aleja su liquidación, y
  una compra que lo amplía la acerca. En isolated, reducir casi no la mueve, pero la compra que venga
  después pesa más en lo que queda, la aleja más y puede dejar entrar otra mayor más abajo.
  Vale el peor, también si es bajar primero llenando compras y después ventas (el motor va
  antes a por las ventas, y el simulador le impone el otro orden); en un empate, por menos de
  un céntimo, el del motor. "Peor" es al cierre de esa vela: no garantiza que una vela gruesa salga
  siempre peor que sus minutos. backtest.md, "Cómo se simula Hyperliquid".
- **La ida y vuelta dentro de una vela.** Si un mismo minuto compra abajo y vende arriba, la vela no
  dice si entre medias el precio pasó por el stop de esa compra. El backtest cobra la ganancia, y
  cuenta cuántas veces pasó y estima cuánto regaló ("Round trip optimism (estimate)"); puede ser más.
  Cuanto más pegados los niveles y los stops, más pesa. `venue.count_round_trip`; docs/backtest.md, "Lo que no
  cubre".
- **La límite atravesada que se llena.** Si el precio pasa de lleno por una orden límite que
  esperaba, en Hyperliquid se ejecuta siempre, entera y a su precio; tocarla sin pasarla no basta
  (hay cola delante). Nautilus 1.231 solo llenaba una por lado en cada tick, y el simulador las
  llena todas por un gancho público de su modelo de llenado. `MarginFillModel` en
  `src/cayiforge/backtest/venue.py`; docs/backtest.md, "Órdenes límite y grid".
- **`marginCanceled`.** Lo que hace Hyperliquid con una límite que, al ir a llenarse, ya no cabe
  en el margen de la cuenta (cabía al ponerla, pero la cuenta ha perdido desde entonces): llena lo
  que cabe y cancela el resto. Le pasa sobre todo a un grid apalancado en cross que baja por su
  rango. El simulador hace lo mismo y lo cuenta en `orders_margin_canceled`. `fill_book` en
  `src/cayiforge/backtest/venue.py`; docs/backtest.md, "El margen al abrir".
- **Límites saltadas (`limits_skipped`).** Las límites que una vela atravesó de lleno y quedaron
  sin llenar. Es un vigía: con el simulador de hoy debe dar 0, y si no, es un fallo suyo y el run
  no se congela. `count_skipped` en `src/cayiforge/backtest/venue.py`.
- **Run de referencia.** Un backtest fijo, con su resultado apuntado en un test, que dice si un
  cambio del simulador movió los números (como los algoritmos de regresión de LEAN). Cada commit
  que toca el simulador dice "mismo resultado" o "cambia resultados" y lo demuestra con ellos.
  `tests/test_reference_runs.py`.
- **Pesimismo por defecto.** En la duda, el backtest elige la versión que te perjudica: una
  estrategia que sobrevive al caso malo es más fiable.
- **Fallar con aviso mejor que mentir en silencio.** Lo que el simulador aún no sabe hacer bien
  (un stop que sigue al precio, límites con caducidad) da un error claro en vez de un resultado falso.
- **Tocar no es atravesar.** Que el precio llegue justo a tu límite no garantiza el fill: puede
  haber otras delante en la cola. El simulador solo llena si el precio pasa al otro lado.
- **Oráculo.** Una segunda implementación, sencilla y escrita aparte, que debe dar exactamente
  lo mismo que la de verdad. Si coinciden, las dos hacen lo que dicen. `tests/test_grid.py`.
- **Test que puede fallar.** Un test solo vale si alguna vez puede ponerse rojo: compruébalo
  rompiendo a propósito lo que vigila.
- **Mutante.** Una copia del código con un fallo metido a propósito (por ejemplo, el drawdown con
  rentabilidades diarias, que sale menos hondo). Si ningún test se pone rojo, esa cifra está sin
  vigilar. Así se vio que los runs de referencia no fijaban el drawdown (Au-3); ahora lo fijan,
  con el Sharpe y el PSR. `tests/test_reference_runs.py`.
- **Error del proxy según el nivel.** Un factor medio (1,93 × Binance) puede acertar en un largo
  constante y fallar en los extremos: con Binance negativo, Hyperliquid seguía en positivo, y con
  funding alto, el factor se pasa. Pesa en una estrategia cuya posición va con el funding o contra
  él. docs/backtest.md, "Modelo del proxy de funding".
- **Stop del bot y stop del exchange.** El del bot lo decide la estrategia al cierre de una vela
  (`stop_k` del grid): no ve lo que pasa dentro de ella ni funciona si el bot cae. El del exchange
  se dispara con el mark aunque el bot no esté: es el de la entrada siguiente. docs/backtest.md,
  "Órdenes límite y grid".
- **Stop loss, take profit y tolerancia.** Un stop o un take son dos precios: el del **disparo**, que
  lo despierta, y el de **tolerancia**, lo peor que aceptas cobrar. Si el precio salta más allá de la
  tolerancia, no se llena: se queda esperando ahí, y la posición sigue abierta. Con ±0,5 %, 1 de cada
  55 stops no se habría llenado al dispararse en cinco semanas movidas; con el ±10 % de la web, ninguno. Un stop
  siempre sale peor que su disparo, y más cuanto más grande es la vela. En el run: "Stops filled",
  "Takes filled", "Stops past their tolerance" y "Stops rejected". backtest.md,
  "Stops y takes".
- **Incubación.** Repetir la estrategia ya elegida, congelada y sin tocarla, sobre datos que nunca
  ha visto porque aún no existían al congelarla: los de Hyperliquid grabados después. Es la única
  prueba fuera de muestra de verdad; si se toca un parámetro, empieza de cero. Se mira con
  `python -m cayiforge.backtest incubate <id>`, que la compara con su banda de referencia y da el
  veredicto (backtest.md, Incubación).
- **Veredicto de la incubación.** Lo que dice el juez al compararla con su banda: `pass`
  (dentro), `fail` (rentabilidad en su p5 o debajo, o drawdown tan hondo como su p95; este,
  también antes de acabar), `review` (por encima del p95: ¿bug o cambio de régimen?) o `void`
  (demasiados huecos en los datos: sin veredicto, para siempre). Los empates cuentan en contra.
  `verdict.py`; backtest.md, Incubación.
- **Banda de referencia.** Con qué se compara una incubación: la congelada relanzada sin tocarla
  desde muchas fechas de inicio (una cada 7 días desde la primera barra del catálogo, cada una tan
  larga como la incubación), en el backtest de siempre. Sus rentabilidades y drawdowns dan los
  percentiles del juez. No son pruebas (no suben la M). `band.compute`; backtest.md,
  Incubación.
- **Abanico (de la banda).** La banda día a día: el p5, el p50 y el p95 de sus ventanas en cada
  día, con la incubación encima. Deja ver si un bache a mitad de camino cabe en lo normal. Solo
  informa: la rentabilidad se juzga al final, y antes solo suspende el drawdown (mirar a medias
  para decidir dispara las falsas alarmas). Sale del camino diario de cada ventana
  (`band.daily`, en `trials/band-days/`) y de cada `check`; lo dibujará la página de Incubación
  (backtest.md, "La banda de referencia").

## Juzgar una estrategia

Todo en backtest.md.

- **Sesgo de selección (sobreajuste).** Si pruebas cien configuraciones sin ninguna ventaja real,
  la mejor parece buena solo por suerte. Cuantas más pruebas, más alto tiene que estar el listón.
  Por eso cada backtest queda apuntado en el registro de pruebas (`backtest/trials.py`).
- **Prueba y familia.** Una prueba es una estrategia con unos parámetros sobre unos datos
  (`trial_key`): repetirla no suma. La familia (`family` en la config) es el grupo de pruebas que
  se juzgan juntas; abrir una nueva pone su contador a cero, así que tiene que ser un acto visible.
- **Repetir una prueba.** Lanzar otra vez lo mismo no suma a M: el resultado nuevo sustituye al
  viejo. Pero solo es "lo mismo" si coincide la `trial_key`: los mismos días, el mismo código de
  la estrategia, los mismos parámetros resueltos y la misma cuenta. Con el final sin fijar y un
  catálogo que ha crecido, la repetición corre más días y es una prueba nueva: M sube y la vieja
  sigue contando. Por eso al repetir se fijan `start` y `end`; los mensajes de `freeze` dicen
  cuáles (`freeze.same_trial`; docs/backtest.md, "Repetir solo es la misma prueba").
- **Una sola máquina de investigación.** El registro de pruebas es una cadena (cada línea lleva
  el hash de la anterior), y dos cadenas que crecen en dos máquinas no se pueden juntar. Así que
  los backtests se lanzan en una sola a la vez; cambiar es un traspaso (foto, push, y la otra
  restaura). En un clon nuevo nada se apunta hasta restaurar el registro (`trials.not_lost`;
  docs/backtest.md, "Una sola máquina de investigación a la vez").
- **Familia de demostración.** Una familia cuyos runs son reales y cuentan en el registro, pero se
  lanzan para ver algo en el panel (una liquidación, el stop de un grid), con parámetros elegidos
  mirando los datos: su DSR no dice nada, así que nunca se congela, tampoco una prueba suya
  relanzada en otra familia (ni la misma prueba con la estrategia editada desde entonces, por su
  clave sin el código, `codeless_key`, con los valores por defecto de la estrategia; en las
  pruebas de antes de la clave, derivada de su run y del código de entonces; ni otra config que
  simula exactamente lo mismo, por sus rentabilidades diarias sin los días sin operar de las
  puntas, salvo si no opera ninguno), y en
  ella solo se lanzan sus configs fijadas. Hoy,
  `panel-demo` (`trials.DEMO_FAMILIES`, `configs/demo/`; docs/backtest.md). Ni el barrido de ejemplo
  (`configs/sweeps/`) ni el registro inventado de `smoke.sh --trials-demo` lo son.
- **Pruebas a escondidas.** Evaluar configs con algo que no apunta en el registro (un calco a mano
  del simulador, una hoja de cálculo o, la más tentadora para un agente, un test de pytest con el
  registro desviado que corre el simulador sobre el catálogo de verdad con parámetros nuevos) y
  lanzar solo la que sale bien: el DSR se calcula con menos pruebas de las hechas y el listón sale
  bajo. Por eso, en una familia que pueda congelarse, las cifras solo se predicen con runs del
  registro (docs/backtest.md, "El registro" y "Familias de demostración").
- **Un modelo cuenta como prueba.** Un modelo de machine learning se entrena dentro del run, con
  sus features e hiperparámetros en `strategy.params`: así cada combinación probada cuenta en M.
  Cargado de un archivo, reentrenarlo cien veces sería la misma prueba. Las estrategias no abren
  archivos ni importan nada que no esté en su lista blanca (un test lo vigila; docs/backtest.md,
  "Un modelo cuenta como prueba").
- **Lista blanca y lista negra.** Dos formas de poner un candado. La negra nombra lo prohibido y
  deja pasar todo lo demás: se le escapa lo que nadie pensó en nombrar. La blanca nombra lo
  permitido y prohíbe el resto: lo nuevo no entra hasta que alguien lo añade a la vista. Aquí,
  la blanca dice qué puede importar una estrategia (`STRATEGY_MAY_IMPORT` en
  `tests/test_trials.py`; antes era una negra, y `xgboost` cargando un modelo de un archivo se
  le colaba) y qué nombres acepta el panel al guardar (`NAME` con `fullmatch` en
  `panel/shelves.py`). El hash del simulador (`backtest/simulator.py`) es una negra a propósito:
  todo el paquete entra salvo lo que se saca, porque ahí lo seguro es contar de más.
- **Lo del panel, fuera del hash.** Si se añade a un archivo del simulador algo que el simulador no
  usa, su hash cambia sin que cambie lo que simula, y bandas e incubación lo toman por otro
  simulador. Por eso las cuentas de la caja largo/corto van en `panel/trade.py`, que llama a
  `backtest/margin.py` sin tocarlo (`test_margin_py_holds_only_what_the_simulator_uses`).
- **Parada por diseño o por un problema.** Una estrategia puede dejar de operar a mitad del
  backtest sin que el run falle. Si es su propia regla (el stop de un grid que sale de su rango),
  el resultado vale; si es un problema (una orden rechazada o denegada, un cierre que no se
  llena), sus cifras son las de una estrategia parada y no se congela. `stop_reason` en cada
  resultado del registro, `freeze.stopped` (docs/backtest.md, "Motivos de parada").
- **Fallo sin repetir.** Un run que falla tras preparar sus datos no da Sharpe ni cuenta en M: si
  era de los peores, el listón saldría bajo. Bloquea congelar su familia hasta relanzar esa config
  con resultado sobre los mismos días y los mismos datos (el catálogo del fallo o el de verdad),
  aunque el código de la estrategia haya cambiado. `trials.unrepeated_failures`;
  docs/backtest.md, "Cada fallo lleva su fase".
- **Ventana real (de un run).** Los días que un backtest corrió de verdad: de la primera barra
  que había a la última, pidiera lo que pidiera la config. Un `end` más allá del último dato, o
  sin poner, corre hasta donde haya datos, y otro día correrá más. Por eso un fallo se da por
  repetido con los mismos días que corrió, no con los pedidos: si el catálogo ha crecido, se
  relanza pidiéndole los del fallo. `window` en cada resultado del registro (`trials.window`).
- **Catálogo de verdad.** Los datos con que se juzga: `data/catalog` del worktree principal. Uno
  de prueba (otra carpeta con otros precios) da resultados que no valen para congelar ni para dar
  por repetido un fallo ocurrido sobre los de verdad. `trials.real_catalog`; comprobación
  `catalog` de `freeze`.
- **Asimetría y curtosis.** Asimetría: si las rentabilidades se tuercen hacia un lado; negativa
  cuando las pérdidas grandes son más frecuentes que las ganancias grandes, como en un grid.
  Curtosis: cuánto pesan los días extremos; 3 en una normal (la "cruda"; pandas da el "exceso",
  que resta 3). Las dos hacen menos fiable un Sharpe. `selection.daily_moments`.
- **PSR (Probabilistic Sharpe Ratio).** Probabilidad de que el Sharpe verdadero sea mayor que un
  umbral (aquí, 0), vistos los días que hay, su asimetría y su curtosis. Con pocos días o colas
  gordas, un Sharpe alto puede no significar nada. `selection.psr`; métrica `psr` de cada run.
- **DSR (Deflated Sharpe Ratio).** El PSR con el umbral subido a lo que daría la mejor de N pruebas
  sin ninguna habilidad (SR0). Para pasar a incubación hace falta 0,95. Ejemplo del paper: un
  Sharpe anual de 2,5 en 5 años parece excelente, pero tras 100 pruebas su DSR es 0,90: no pasa.
  `selection.dsr`; comando `trials`.
- **N de ruptura.** Cuántas pruebas podrías haber hecho y que la elegida siguiera pasando: en el
  ejemplo del paper, 46. Si tu familia ya tiene más, no pasa. Columna `break_n` de `trials`.
- **N efectivo.** Probar 20 y 21 niveles es casi la misma prueba: N^ descuenta lo que se parecen
  por su correlación. El paper avisa de que falla con muchas pruebas y pocos días, así que el
  listón se calcula con el número bruto y N^ solo se enseña.
- **MinTRL (longitud mínima del historial).** Cuántos días harían falta para que el Sharpe
  observado pasara el listón. Columna `min_days` de `trials`.
- **Listón con otros supuestos.** El listón del DSR sale de todas las pruebas de la familia, no
  solo de la elegida: si el resultado que cuenta de otra se simuló con comisiones a 0, el listón no
  es el pesimista. `freeze` no congela así (`family_assumptions`, Au-9-c). Lo mismo si salió de
  un catálogo que no es el de verdad (`family_catalog`, Reg-1): se avisa al lanzar, porque
  repetirlo sobre el de verdad solo lo sustituye si sale la misma prueba.
- **Congelar.** Fijar en git la configuración elegida antes de incubarla, con un commit y al menos
  un sello (`freeze`; sin sello, no congela). La incubación cuenta desde su sello: un testigo
  externo de que la config existía antes que los datos con que se la juzga.
- **Congelada huérfana.** La que quedó en git sin su evento `freeze` en el registro, porque
  `freeze` se cortó entre el commit y el evento: nunca incubaría. El evento no se apunta a mano:
  `python -m cayiforge.backtest freeze --recover <id>` comprueba que lo es, revierte su commit
  y la congela otra vez, con el mismo nombre, un id nuevo y sellos nuevos (docs/backtest.md, "La
  huérfana y `freeze --recover`").
- **Id de la congelada.** Su identidad, que no se repite nunca: fecha y hora de congelar, nombre y
  4 hex al azar (`20261130-153000-gn-l20-r20-a1b2`). Lo llevan su archivo, sus sellos y su
  evento; el nombre, en cambio, se repite tras `--recover`. El panel enseña el nombre en grande y
  el id en gris (docs/backtest.md, "El id de la congelada").
- **Sello de tiempo (RFC 3161).** Una autoridad de sellado (TSA) firma "esta huella existía a esta
  hora" sin ver el archivo, solo su sha256. `freeze` pide uno a DigiCert y otro a Sectigo, y se
  verifican sin red contra sus raíces guardadas en el repo (docs/backtest.md, "El sello").
- **Atada a GitHub (el remoto subido).** Una congelada no incuba mientras solo exista en este PC:
  al arrancar y en el veredicto, `incubate` pregunta a GitHub (`git ls-remote`, un toque de la
  llave) si allí están su commit, su evento y su banda. Prueba que se subió y que nadie rehízo
  después el registro, no que pasó por `freeze` (docs/backtest.md, "Subida a GitHub").
- **Forzar una rama (y protegerla).** Un `git push --force` (o con `+`) sustituye la historia de
  una rama en GitHub en vez de solo añadir. En `main` o `registro` dejaría sin veredicto a toda
  congelada en incubación, así que nunca se fuerzan. GitHub puede prohibirlo (protección de
  ramas; docs/equipo.md, "Push").
- **Reglas con fecha (tabla efectiva).** Las reglas de un exchange cambian (comisiones,
  apalancamiento máximo). En vez de escribir el valor de hoy en el código, se guarda una tabla
  con una fila por cambio y su fecha de entrada, y cada simulación usa la última vigente. Así
  cambiar una regla es añadir una fila, no tocar el simulador. `hl_rules.toml`;
  backtest.md, "Las reglas de Hyperliquid, con fecha".
- **Reglas más duras o más baratas (Fam-1).** Una prueba simulada con comisiones más altas que
  las de hoy salió peor de lo que saldría hoy, y sigue contando para el listón. Su cifra es
  pesimista, pero el listón no siempre: sale de la varianza entre las pruebas de la familia, y
  una cifra más baja puede bajarlo. Por eso solo vale con las reglas de una fila de la tabla (un
  cambio oficial de Hyperliquid), no con unas escritas a mano. Con comisiones más bajas salió
  mejor de lo que hoy se puede conseguir: hay que repetirla antes de congelar.
  `hl_rules.standing`, `freeze.family_rules`; backtest.md, "Las reglas de
  Hyperliquid, con fecha".
- **Veredicto principal y secundario (preespecificado).** Si puede haber dos formas de juzgar
  un experimento, se escribe antes de empezar cuál manda y cuál solo informa; elegirlo después,
  con los resultados delante, es quedarse con el que sale bien. Aquí manda el veredicto con las
  reglas de Hyperliquid selladas, y las cifras con las reglas del día del veredicto solo informan
  (`incubation.verdicts`, `secondary`; backtest.md, Incubación).
- **Puerta dura.** Lo que tiene que pasar antes de la primera congelada real: una ronda completa
  de revisión de freeze, el sello y la incubación, y un ensayo de punta a punta (congelar, sellar,
  arrancar la incubación). Sobre el código de Nautilus 1, sin esperar al port a la 2.0 (Cayi,
  2026-11-26). docs/backtest.md, "Las cinco garantías de freeze, el sello y la incubación".

## Gráficos

- **R:R neto.** Lo que se gana al objetivo dividido entre lo que se pierde en el stop, contando las
  comisiones y el deslizamiento de entrar y de salir: a 10x con el stop al 1 %, los costes se comen
  una sexta parte del R:R bruto. Es el grande de la caja largo/corto (`panel/position.py`).
- **La liquidación de la caja.** El precio al que una posición aislada pierde su margen de
  mantenimiento: si el stop queda más allá, salta antes la liquidación y se pierde todo el margen.
  La calcula `margin_call_price` del simulador (`backtest/margin.py`).
- **Funding estimado.** Lo que pagaría o cobraría al día la posición con la media de 7 días del
  funding grabado de Hyperliquid; una estimación con su fecha, que no entra en el R:R porque
  depende de cuánto dure (`panel/position.py`, `funding`). Con el último pago de más de un día,
  sale igual con ", old": la fecha dice cuánto vale.
- **Margen que no cabe.** La cantidad de la caja sale del riesgo, no de la cuenta: con el stop muy
  cerca y poco apalancamiento, el margen pasa de la cuenta y Hyperliquid no la abriría. La ficha lo
  dice y con cuántos x cabría; la cantidad no se toca (`margin.fits`, vía `panel/trade.py`).
- **`in_view`.** En el ⧉ de un Chart, si un dibujo se ve: también la horizontal puesta antes de lo
  que se ve o el rayo que entra por un lado, y no lo que queda por encima o por debajo de los
  precios a la vista (`inView`, `web/src/drawing/model.ts`).

- **Imán.** Pega el punto de un dibujo al precio más cercano de la vela (apertura, máximo, mínimo o
  cierre): débil solo si está cerca, fuerte siempre. Así una línea toca de verdad la mecha. Botón
  de la barra de dibujo y `Space d m`/`M` (`web/src/drawing/bar.ts`).

- **Escala logarítmica.** La misma altura en el eje es el mismo % de cambio, no la misma cantidad:
  con BTC de 4.000 a 100.000 (2019-2026), solo así se comparan movimientos de épocas distintas.
  En el panel, la de partida; botón LOG o Alt+L (`setLogScale` en
  `web/src/charts/lwc/timechart.ts`).
- **Escala automática.** El eje de precios se ajusta solo a lo que se ve. Al arrastrar el eje pasa
  a manual y se queda quieto; el botón AUTO o Alt+A la encienden y apagan, y Alt+R o el doble clic
  en el eje la devuelven.
- **Vista libre (modo volátil).** Una mirada de un momento: Alt+rueda o Alt+arrastre mueven
  también los precios, sin tocar la escala que tenías (AUTO o la manual), que vuelve sola al
  navegar sin Alt. Así se mira de cerca un detalle sin perder la escala con la que trabajas. En el
  panel la avisa FREE; `createFreeView` en `web/src/charts/lwc/free.ts`.
- **Hueco de datos.** Velas que faltan entre dos que sí hay. En cripto el mercado no cierra, así que
  siempre es un fallo de los datos (Binance tardó días en publicar el 2026-10-28). Los gráficos lo
  marcan con una raya gris discontinua: `gaps` en `src/cayiforge/panel/api.py`.
- **Rango lógico.** Lo visible contado en posiciones de vela (0 = la primera) en vez de fechas.
  Como todos los gráficos de un run tienen las mismas velas, se sincronizan copiando ese rango;
  rueda y teclado lo mueven igual: `web/src/charts/range.ts`.
- **Contraste (WCAG).** Cuánto se separa la claridad de dos colores, de 1:1 (iguales) a 21:1
  (negro sobre blanco). El estándar de accesibilidad web pide 4,5:1 para texto y 3:1 para líneas
  de gráfico y para el estado de un botón. Aquí se mide también con un filtro de luz azul
  (gammastep), que apaga los azules: el azul de TradingView bajaba de 3,7:1 a 2,0:1 de noche.
  `web/test/contrast.test.mjs`, en check.sh.
- **Downsampling MinMax.** Para dibujar una serie de millones de puntos sin que pese: se parte en
  tramos y de cada uno se quedan el mínimo y el máximo, con sus instantes. Quedarse con uno por
  tramo (el último, o solo el mínimo) borra picos o valles; así la línea dibuja la misma forma. Lo
  usan plotly-resampler y tsdownsample. En el informe HTML: `thin` en
  `src/cayiforge/backtest/report.py`.
- **EMA (media móvil exponencial).** Media de los cierres que pesa más los recientes: cada vela,
  alfa · cierre + (1 − alfa) · la anterior, con alfa = 2/(n + 1). Necesita un valor de partida: aquí
  la media simple de las n primeras velas, así que no hay EMA hasta la vela n (el calentamiento), y
  aun después tarda unas 2n o 3n velas en olvidar ese arranque. La misma, sobre el volumen en vez
  del cierre, da las dos medias de la franja del volumen (5 y 10, como Binance). `ema` en
  `web/src/indicators.ts`; las del volumen, en `studiesOf` (`web/src/studies.ts`).
- **Bandas de Bollinger.** La media simple de n cierres y, encima y debajo, k desviaciones típicas
  de esos mismos cierres (de fábrica, 20 y 2): se ensanchan cuando el precio se agita y se estrechan
  cuando se calma. Desviación poblacional (entre n, no n − 1), como TradingView. `bollinger` en
  `web/src/indicators.ts`.
- **%B de Bollinger.** Dónde cierra la vela respecto a sus bandas: (cierre − banda baja) / (alta −
  baja). 0 es la banda baja, 1 la alta y 0,5 la media; por encima de 1 o por debajo de 0, fuera de
  ellas. Con las bandas cerradas (velas planas) no hay valor. `percentB` en
  `web/src/indicators.ts`.
- **Indicadores propios.** Los mismos indicadores escritos dos veces, en TypeScript para el panel y
  en Python para las alarmas y las estrategias, con una tabla de casos que los dos tienen que dar
  bit a bit: si se separan, `check.sh` falla. No se usan los de Nautilus 1.231 porque su
  Bollinger y su EMA salen distintos de los del gráfico, y una alarma sonaría en otra vela.
  `src/cayiforge/indicators.py`, `tests/fixtures/indicators-cases.json`
  (docs/nautilus-2.md, "Los indicadores").
- **Ruptura fallida (failed break, la trampa).** El precio pasa un nivel y vuelve a cerrar del
  lado de donde venía (o desde justo en él), en la misma vela (solo la mecha) o pocas después: la
  ruptura no aguantó.
  No es el retest, que cierra al otro lado y vuelve a tocar el nivel desde allí. Es el "doble
  check" de las alarmas: `mode = "failed_break"` en `src/cayiforge/alarms/price.py`
  (alarmas.md). En 1m la mecha pasa el nivel por unos dólares: mejor en 15m o 4h.
- **Aviso fresco y recuperado.** Fresco: el vivo lo detecta poco después del cierre de su vela
  (`live.FRESH_MS`). Uno que no es urgente solo suena si es fresco; uno urgente, con hasta 6 h de
  retraso (`URGENT_MAX_DELAY`), y de varios atrasados de una alarma, solo el más reciente.
  Recuperado: el que no suena por sí solo; va, sin sonido, en un resumen. `live.sounds` (alarmas.md, "En vivo").
- **Paridad (vivo frente al Lab).** Comprobar que el vivo dio los mismos avisos que da el Lab
  sobre las mismas velas, y explicar cada diferencia. La orden `parity`
  (alarmas.md, "Comparar el vivo con el Lab").
- **Repainting.** Lo que un indicador calcula en tiempo real no es lo que calcula después sobre la
  historia: la vela se corrigió, o se miró antes de cerrar. Es lo que `parity` busca y explica.
- **TPO (Time Price Opportunity).** El perfil de tiempo de un periodo (un día, una semana, un
  mes): cada media hora marca las filas de precio por las que pasó, con una letra o un bloque, y
  cada fila crece con las medias horas que el precio estuvo en ella. Mide tiempo en cada precio, no
  volumen. En el panel, como el de ATAS, siempre de velas de 30m y debajo de las velas;
  `src/cayiforge/panel/tpo.py` lo cuenta y `web/src/charts/lwc/tpo.ts` lo pinta.
- **POC (Point of Control).** La fila de un perfil con más marcas: el precio donde más tiempo
  estuvo. Si empatan varias, la regla decide cuál (en el panel, la de ATAS: la más cercana al
  centro del rango y, si siguen, la de arriba), y eso puede moverlo mucho: el 2026-08-27 de
  Hyperliquid, 1.300 $ según el grosor de la fila. `poc` en `src/cayiforge/panel/tpo.py`.
- **Value Area.** La zona alrededor del POC que reúne el 70 % de las marcas; su borde de arriba es
  el VAH y el de abajo, el VAL. Se construye desde el POC añadiendo cada vez el lado con más marcas
  (de dos en dos filas, en ATAS). `value_area` en `src/cayiforge/panel/tpo.py`; en el panel, en
  gris, como el POC.
- **POC desnudo (naked POC).** El POC de un perfil que ningún precio posterior ha vuelto a tocar:
  se prolonga hacia la derecha hasta que la mecha de una vela pisa su fila, porque el precio suele
  volver a él. Se mira con toda la historia del catálogo, no solo con el run que se ve.
  `first_touches` en `src/cayiforge/panel/tpo.py`; en el panel, el interruptor Naked POCs.
- **Perfil de volumen.** El hermano del TPO que mide volumen en vez de tiempo: cada fila de precio
  crece con lo que se negoció en ella en el periodo, y su POC es la fila con más volumen. Lo exacto
  sale de cada operación; aquí, sin ellas, es una estimación (≈): el volumen de cada vela de 1m se
  reparte a partes iguales por las filas de su rango, y por eso la fila no baja de 5 por diez mil
  del precio (más fina, el POC estimado rara vez cae en la fila del real).
  `src/cayiforge/panel/volprofile.py` lo cuenta y `web/src/charts/lwc/vprofile.ts` lo pinta.
- **Initial Balance (IB).** El rango de la primera hora de una sesión (en el panel, de las 00:00
  a la 01:00 UTC de cada perfil de día): de ahí salen muchas lecturas del día, como si el precio lo
  rompe o vuelve a él. `initial_balance` en `src/cayiforge/panel/tpo.py`; en el panel, apagado de
  fábrica, una barra ámbar de 4 px en el borde izquierdo del perfil, por encima de las velas.
- **Single print.** Una fila del TPO con una sola marca: el precio pasó por ahí una vez, deprisa, y
  no volvió en el periodo. Suelen quedar como huecos a los que el precio regresa. Con filas finas
  salen muchos (un 11-13 % de las filas de un día). `single_prints` en `src/cayiforge/panel/tpo.py`.
- **Cola (tail).** Single prints seguidos pegados al máximo del perfil (cola vendedora: arriba se
  rechazó el precio) o al mínimo (compradora). Cuántas filas hacen falta es un ajuste: con la fila
  fina, una de 2 sale casi todos los días, así que en el panel son 5 de fábrica. `tails` en
  `src/cayiforge/panel/tpo.py`.
- **Perfil juntado (merge).** Varios periodos seguidos contados como un solo perfil, para ver una
  zona de equilibrio de varios días con su POC y su VA. Solo se guardan los cortes quitados (las
  uniones), nunca los perfiles calculados. `join_periods` en `src/cayiforge/panel/tpo.py`; en el
  panel, Alt++ y Alt+− (`web/src/joins.ts`).
- **ΔE (OKLab).** Cuánto se distinguen dos colores a la vista, no solo en claridad como el
  contraste: la distancia entre ellos en OKLab, un espacio de color hecho para que distancias
  iguales se vean iguales (aquí ×100; por debajo de ~10 cuesta separarlos). Con él se eligen
  colores que no se confundan con las velas ni con los fills, también con el filtro de 3000 K.
- **Recorte (halo).** Un borde de 1 px del color del fondo alrededor de cada vela, pintado debajo
  de ella y encima de lo que tiene detrás: así la vela solo toca fondo y se lee igual sobre
  cualquier color. Sin él, la vela gris se perdía sobre el amarillo del TPO (1,02:1). En el panel,
  con el TPO o el perfil de volumen a la vista, de cerca y de lejos (A1 y Vel-zoom = b);
  `web/src/charts/lwc/candlehalo.ts`.
- **Velas juntas de lejos (conflation).** Cuando caben varias velas en un píxel, Lightweight
  Charts pinta cada grupo como una sola, con su máximo y su mínimo: así no se pierden los picos y
  cada fotograma cuesta menos. El recorte las junta igual; `enableConflation` en
  `web/src/charts/lwc/base.ts` y `conflatedGroup` en `lwc/candlebox.ts`.
- **CSP (Content-Security-Policy).** Una lista que el servidor manda con cada página y el
  navegador obedece: de dónde puede cargar scripts, estilos e imágenes, con quién puede hablar y
  quién puede meterla en un marco. La del panel dice "solo de este mismo servidor": si se colara
  código en una nota o en un espacio importado, no podría cargar nada de fuera ni mandar tus datos
  a otro sitio, salvo navegando a él (un enlace). Es una segunda capa, no un muro, y no afecta a
  las extensiones (Vimium).
  `CONTENT_SECURITY_POLICY` en `src/cayiforge/panel/api.py`; la regla, en panel.md.
- **CSRF (falsificación de peticiones entre sitios).** Una página cualquiera abierta en el
  navegador puede mandar peticiones a otro sitio, también a 127.0.0.1, y el navegador las envía:
  no deja leer la respuesta, pero la petición ya hizo su efecto. Contra lo que solo lee no hace
  nada; lo que escribe (los estantes del panel) exige JSON, una cabecera propia y `Sec-Fetch-Site:
  same-origin`, y comprueba `Origin`. La regla, en panel.md; `same_origin` en
  `src/cayiforge/panel/shelves.py`. Congelar desde la vista de pruebas sigue siendo copiar el
  comando: el panel no escribe nada de lo que juzga.
- **Espacio de trabajo.** Una forma de trabajar guardada con nombre: el run abierto, los gráficos y
  su disposición, el marco y los interruptores de cada uno, los indicadores con sus ajustes y la
  ayuda al pasar el ratón; cargarlo vuelve a ese run con todo como estaba. Va en el disco de este
  equipo (`workspaces/` del principal, fuera de git), no en el navegador, para que sirva en
  cualquier navegador o puerto; a otro equipo, solo con Export e Import. `web/src/workspaces.ts`;
  el bloque Workspace del menú ⚙, en `web/src/workspacemenu.ts`.
- **Entry price (avg).** El precio medio de entrada de la posición abierta: la media de sus fills,
  ponderada por cantidad, sin comisiones ni funding. No es el break-even, que sí los cuenta (Binance
  enseña los dos). En el panel, una línea en escalera sobre el precio, con su valor al cierre de
  cada vela y cortada sin posición. `avg_px` de equity.parquet (`backtest/venue.py`); en el panel,
  `runLineStudy` en `web/src/studies.ts`.
- **Liq. price.** El precio al que el simulador liquidaría la posición abierta, con la misma cuenta
  que dispara la liquidación (`margin_call_price` en `backtest/margin.py`). En el panel va al cierre
  de cada vela y con el precio de la vela, no con el mark: una mecha que cruza la línea no es una
  liquidación, porque dentro de la vela el precio de liquidación era otro. Sin precio con posición
  abierta, ninguno positivo la liquida (cross a casi 1x). `liq_price` de equity.parquet.
- **Marcas del run.** Lo que le pasó al run marcado en su vela: la liquidación (pastilla "LIQ" y
  contorno en su triángulo), la parada del grid (pastilla "STOP" y una raya vertical sólida) y el
  cierre por fin de datos ("end of data"), que sin marca parecería una señal. Salen solo de lo que
  el run guardó, nunca de orders.parquet, que en un liquidado trae una orden que no ocurrió. La
  consecuencia de la liquidación se lee por el signo del forfeit, no por si fue backstop.
  `panel/events.py`; en el panel, `web/src/marks.ts` y la fila "Marks" de la leyenda.
- **Leader (tecla líder).** Una tecla que no hace nada por sí sola y abre un menú de letras: en el
  panel, Espacio con el ratón sobre un gráfico, y luego `v l` cambia el log. Viene de Neovim
  (LazyVim usa Espacio, y which-key enseña abajo qué hace cada letra). Así caben muchos atajos sin
  agotar las Alt+letra, y las letras no chocan con Vimium, que deja pasar las teclas a una casilla
  de texto enfocada. Esc retrocede un paso. `web/src/leader.ts` (docs/panel.md, "Atajos").
- **Gesto de rueda.** Chrome agrupa en un gesto las vueltas de rueda seguidas y las manda todas
  al elemento que había bajo el ratón al empezar: un gráfico que pasa por debajo mientras baja la
  página ni se entera, y no amplía. Por si otro navegador sí se las diera, el gráfico deja pasar
  las que no se pueden frenar (`cancelable` falso, como las de un gesto que la página ya empezó a
  bajar). Así se cumple "la rueda sobre un gráfico amplía; fuera, baja la página".
  `web/src/charts/lwc/timechart.ts` (docs/panel.md, "La página hace scroll").
- **Pliegue (above the fold).** Lo que se ve de una página nada más abrirla, sin bajar: viene de
  los periódicos doblados, donde lo de encima del doblez se ve en el quiosco. En el panel, el
  header, la fila del run y la fila de arriba llenando justo el resto de la ventana; de fábrica no
  hay nada debajo (Equity y Trades son pestañas del Chart), y lo que se arrastre debajo se ve
  bajando la página, como en Binance. `web/src/pageheight.ts` (docs/panel.md, "La página
  hace scroll").
- **Ríos (texto justificado).** Al justificar, el blanco que sobra en una línea se reparte entre
  sus palabras; en una columna estrecha quedan pocas palabras muy separadas, y esos huecos, uno
  debajo de otro, se leen como un río blanco. Partir palabras con guion los cierra. Por eso en las
  fichas de ayuda se justifican los párrafos, el Ojo y el glosario, pero no las explicaciones de
  las filas, en su columna estrecha (Fi-8b; docs/panel.md, "Las fichas de ayuda"; `style.css`).

## Código

- **Crate y `Cargo.lock`.** Una crate es un paquete de Rust (como un paquete de PyPI); el
  `Cargo.lock` fija la versión y la huella de cada una, también de las que arrastran. Cada una
  es código ajeno que se examina antes de entrar. `server/cayi-notify/Cargo.lock`.
- **Binario estático.** Un programa que lleva dentro todas sus bibliotecas y corre en cualquier
  Linux de su arquitectura sin instalar nada. Así `cayi-notify`, compilado en este PC con Nix,
  corre en el Debian del servidor (`file` dice `static-pie linked`).

- **Linter.** Programa que lee el código sin ejecutarlo y avisa de errores, malas prácticas y reglas
  de estilo incumplidas. Aquí son `ruff` (Python) y Biome (TypeScript), y `scripts/check.sh` los
  pasa antes de los tests: una regla que comprueba una máquina no se olvida.
- **Formateador.** Reescribe el código con un único estilo (sangría, comillas, saltos de línea), así
  nadie discute de formato y los diffs solo enseñan cambios de verdad. `ruff format` y
  `pnpm --dir web fix` (Biome, configurado en `web/biome.jsonc`).
- **Nombre con hash (cache busting).** Al compilar, Vite pone en el nombre de cada archivo una
  huella de su contenido (`logo-BtSzQRzo.png`): si el archivo cambia, cambia el nombre, y el
  navegador lo pide de nuevo aunque guarde el viejo. Así el servidor deja que el navegador guarde
  todo menos el `index.html`, que nunca guarda (`Interface`, `panel/api.py`). Lo de
  `web/public/` se copia tal cual, sin hash: por eso el logo y el favicon van en `web/src/assets/`.
- **Back-forward cache (bfcache).** Al ir a otra página en la misma pestaña, el navegador guarda
  la de antes entera, viva y congelada, para que Atrás la devuelva al instante. Con el Lab, eso
  eran sus gráficos (cientos de MB) ocupando memoria mientras se miraba Data: el Lab los suelta al
  irse y se recarga si vuelve con Atrás (docs/panel.md, "Un solo puerto").
- **Trozos de un PNG (chunks).** Un PNG es una lista de trozos con nombre: `IHDR` (el tamaño),
  `IDAT` (la imagen) e `IEND` (el final) bastan; los demás son metadatos (texto, fecha, perfil de
  color…). En git se quedarían para
  siempre sin aportar nada: el logo y el favicon del panel llevan solo los tres (docs/panel.md, "El
  logo y el favicon").
- **Docstring.** Texto entre `"""` al principio de un módulo o función que explica qué hace. Se lee
  con `help()` y en el editor. La convención del proyecto está en AGENTS.md, "Estilo de código".
- **Comprobador de tipos.** Lee las anotaciones (`x: float | None`) y avisa cuando un valor puede no
  ser del tipo que se usa, sin ejecutar nada: por ejemplo, un `None` que llega a `min`. Aquí es
  basedpyright, configurado en `pyproject.toml` y pasado por `scripts/check.sh`.
- **Baseline.** Lista de los errores que ya había al activar una comprobación, guardada en el repo
  (`.basedpyright/baseline.json`). Solo fallan los nuevos; los viejos se pagan poco a poco. Al
  arreglar uno, basedpyright lo quita de la lista, y ese cambio se commitea con el arreglo:
  `check.sh` falla mientras no esté añadido, porque una entrada sobrante taparía un error nuevo.
- **Alias de tipo.** Un nombre para un tipo largo, que dice en un solo sitio qué es cada parte y
  deja leerse a las firmas que lo usan: `type FundingPayment = tuple[int, float, float, bool]` en
  `src/cayiforge/backtest/venue.py`.
- **Protocol.** Un tipo definido por los métodos que tiene, no por la clase de la que hereda: vale
  cualquier objeto que los tenga. Sirve para anotar objetos de una librería que no comparten base,
  como las estadísticas de Nautilus: `ReturnsStatistic` en `src/cayiforge/backtest/metrics.py`.
- **Singleton.** Una clase que, en vez de crear un objeto nuevo cada vez, devuelve el que ya creó
  con esos mismos argumentos. Ahorra trabajo, pero muerde con rutas relativas: `data/catalog`
  pedido desde otra carpeta devuelve el catálogo de la primera. Por eso `ParquetDataCatalog` de
  Nautilus se abre con ruta absoluta en `src/cayiforge/data/ingest.py` (docs/datos.md).
- **Worktree.** Otra copia de trabajo del mismo repo, en su propia carpeta y su propia rama, para que
  dos agentes trabajen a la vez sin pisarse. Cada uno tiene su puerto (`.env.worktree`) y ve el
  catálogo a través de un enlace (symlink), por el que la ingesta no escribe sin
  `--allow-symlinked-data` (docs/panel.md, docs/datos.md).
- **Smoke (prueba de humo).** Encender el aparato entero y ver que no sale humo. Aquí, levantar
  el panel de verdad en un Chromium sin ventana, con runs reales, y que un robot lo recorra como
  tú: abre pestañas, pulsa botones y teclas, mira colores y posiciones, y falla con cualquier
  error de consola. Los tests de `check.sh` prueban piezas sueltas; el smoke, que juntas funcionan
  en un navegador. `scripts/smoke.sh` (el robot, `web/smoke.mjs`), unos 80 s por pasada. No ve extensiones como Vimium: eso queda para tu prueba a mano.
- **Hook (gancho).** Una orden que un programa ejecuta él solo en un momento fijo, sin que nadie se
  acuerde de lanzarla.
- **localStorage.** Un pequeño almacén de texto que cada web tiene en el navegador: sobrevive a
  recargar y a cerrar, pero es de ese navegador y ese equipo, y se pierde si se borran los datos
  del sitio. El panel guarda ahí sus preferencias (`web/src/prefs.ts`), con la versión en la
  clave: si cambia lo que se guarda, se sube y lo viejo se ignora en vez de romper la página.
- **Contrato y proveedor de secretos.** El contrato dice qué secretos necesita el proyecto, sin
  valores, y va en el repo (`secretspec.toml`, de SecretSpec); el proveedor es dónde guarda cada
  máquina los valores (un llavero, `pass`…) y no va en el repo. Los del bot nunca entran en ese contrato (docs/live.md).

- **Un toque de la llave que no se espera.** No se toca, y se pregunta quién lo pide.

## Live

- **Reconciliar.** Comparar lo que el bot cree que tiene (posición, órdenes abiertas) con lo que
  hay de verdad en la cuenta del exchange, y ajustarse a lo real. Evita que el bot se pelee con un
  cambio hecho desde fuera, como un cierre a mano en una emergencia. Aún sin código: la regla está
  en live.md, "Cuenta del bot".
- **Paper trading (papel).** Operar con dinero ficticio sobre precios reales. El sandbox de
  Nautilus llena cada límite en cuanto el precio la toca y no cobra funding: solo para la mecánica
  en el testnet (live.md, "Antes del primer dinero real"). Nuestro bot de papel usa
  nuestro simulador sobre lo grabado de Hyperliquid, cuenta en la M de su familia desde que se
  lanza (nunca en V ni en N^) y no es evidencia de rendimiento: eso es la incubación.
  `backtest/paper.py`;
  backtest.md, "Papel".
- **Dead man's switch.** Un mecanismo que actúa solo si dejas de dar señales de vida, como el
  pedal del maquinista. El de Hyperliquid cancela todas las órdenes abiertas, y los stops cuentan
  como abiertas: no sirve para un grid con stops, hará falta un vigilante propio. live.md.
- **Estados del RiskEngine.** El freno de Nautilus: `HALTED` rechaza toda orden nueva, y
  `REDUCING`, las compras si vas largo y las ventas si vas corto (en plano deja abrir, y una venta
  mayor que el largo le da la vuelta). Ninguno toca las órdenes ya puestas, que siguen llenándose:
  nuestros límites de pérdida irán sobre ellos y además cancelarán el grid. live.md.
- **El apalancamiento lo guarda la cuenta.** Hyperliquid comprueba el margen con el apalancamiento
  y el modo (cross o isolated) que tiene guardados la cuenta, no con los de nuestra config; una
  cuenta nueva empieza en cross. El bot tendrá que leerlos al arrancar y negarse si no cuadran.
  live.md, "Solo arranca lo congelado".

## Servidor

- **Repartidor, bandeja y sobre.** El vivo no habla con Telegram: deja cada aviso en un archivo
  (un sobre) en una carpeta (la bandeja), y otro programa, el repartidor, los lleva y apunta qué
  entregó. Así el que decide qué avisar no tiene red ni token. `server/cayi-notify/` ("El sobre").
- **Al menos una vez.** Una entrega que, si algo falla a medias, se repite antes que perderse: el
  repartidor apunta el envío después de hacerlo, así que si muere entre las dos lo manda otra vez.
  Lo contrario, "como mucho una vez", podría perder un aviso. `cayi-notify`.
- **Contraseña de aplicación.** Una contraseña que Google crea para un programa, distinta de la tuya y
  que se revoca sola. Abre el buzón entero, no solo el envío: por eso los avisos salen de una cuenta
  aparte y vacía. servidor.md, "Las alarmas: qué pasa si…".

- **Servicio y timer de systemd.** systemd arranca y vigila programas en Linux. Un servicio
  `oneshot` es un programa que hace su trabajo y acaba; un timer lo lanza a sus horas, como cron,
  y con `Persistent=true` recupera la ejecución que se perdió con el equipo apagado.
  `server/hl-recorder/hl-recorder.{service,timer}`.
- **Usuario de sistema.** Una cuenta sin contraseña, shell ni home, solo para que un servicio
  corra sin los permisos de nadie más. `DynamicUser` crea una en cada ejecución, pero esconde sus
  datos a los demás usuarios, y ops tenía que leerlos: por eso aquí es fija, `hl-recorder`
  (servidor.md).
- **Endurecimiento (sandboxing).** Quitarle a un servicio todo lo que no necesita: escribir fuera
  de su directorio, ver /home, privilegios, tipos de socket, llamadas al sistema. Si lo atacan, el
  daño queda dentro. `systemd-analyze security` lo puntúa. `hl-recorder.service`.
- **Peso de API (rate limit).** Hyperliquid da a cada IP 1200 de "peso" por minuto y cada petición
  gasta según lo que pide y lo que devuelve; pasarse da 429 y espera. El grabador gasta unos 150
  cada 4 h (servidor.md).
- **Escribir sin sobrescribir (`link`).** Para guardar algo que no se debe pisar nunca: se escribe
  en un temporal y se enlaza con su nombre definitivo, y el enlace falla si el nombre ya existe (un
  rename lo sustituiría). `save` en `server/hl-recorder/hl_recorder.py` y en
  `src/cayiforge/data/recorded.py`.
- **Desplegar desde un commit (`git archive`).** Se instala en el servidor exactamente lo que hay
  en un commit revisado de GitHub, empaquetado con `git archive` y enviado por ssh, nunca un
  checkout local con cambios. `scripts/deploy-hl-recorder.sh`.
- **tar por ssh en una conexión.** Para traer muchos archivos con un solo toque de llave USB: el
  servidor los empaqueta en un tar por la salida de ssh y el PC lo recibe entero antes de usarlo.
  Más simple que rsync (que hace falta instalar en el servidor) mientras quepa todo en unos MB.
  `scripts/record-hyperliquid.sh --pull`.
- **Interruptor de hombre muerto (dead man's switch).** Una alarma que salta cuando algo deja
  de dar señales, no cuando da una mala: el grabador avisa a Healthchecks.io cada vez que acaba,
  y si los avisos dejan de llegar (servidor caído, timer parado), Healthchecks.io escribe a Cayi.
  Detecta justo los fallos que el propio programa no puede contar. `ping` en
  `server/hl-recorder/hl_recorder.py`; servidor.md, "La alarma".
- **Vuelta atrás (rollback).** Si una actualización falla al probarla, se deja todo como estaba
  antes en vez de a medias. `install.sh` la hace sola con la grabación de prueba.
- **Registro solo-añadir (append-only).** Un archivo al que solo se le añaden líneas, nunca se
  cambian ni se borran: guarda la historia de lo que pasó aunque luego se borre lo demás. Aquí,
  qué trajo cada `--pull`, qué se cuadró y qué rellenó el catálogo. `ledger.py`.
- **Raíz de confianza.** Lo último en lo que se confía sin comprobarlo, porque con ello se
  comprueba todo lo demás. Aquí, la API oficial de Hyperliquid: lo grabado se cuadra con ella.
  servidor.md, "Lo que no cubre".
- **Revocar.** Retirar algo que se dio por bueno cuando se descubre que su origen no era de fiar.
  Aquí, quitar del catálogo lo rellenado por pulls de un servidor manipulado: `--revoke-since`.
