// La capa propia entre el panel y la librería de gráficos (docs/panel.md). El resto del panel solo
// ve estas interfaces; Lightweight Charts se importa únicamente en lwc/. Si hubiera que cambiar de
// librería, o el plugin de dibujos dejara de mantenerse, se reescribe esa carpeta y nada más.
//
// Tiempos en segundos UTC, cada vela con su apertura. Cada gráfico tiene las posiciones de sus
// velas: dos gráficos con las mismas velas (el precio principal y la equity) se sincronizan por
// posición; de marcos distintos, por instante, pasando por timeaxis.ts. Un gráfico no sabe de los
// demás: avisa de lo que hace la persona (onCursor, onRange) y acepta lo que le ponen (setCursor,
// setBand, setRange); quién sigue a quién lo decide sync.ts.

import type { Drawing, Point } from '../drawing/model'

export interface Candle {
  time: number
  open: number
  high: number
  low: number
  close: number
  volume: number
}

/** Un fill sobre el precio: el triángulo apunta a `price` en la vela `time`. Con `outline`, lleva
 *  un contorno de ese color (el de la liquidación, Mk-1-b). */
export interface Marker {
  time: number
  price: number
  side: 'buy' | 'sell'
  outline?: string
}

/** Una marca del run sobre el precio, en la vela `time`: `text` en `color`, en una pastilla
 *  (`boxed`) o suelto, al otro lado del triángulo de su fill (`side`, con la punta en `price`), o
 *  encima de la vela si no tiene fill (`side` null). */
export interface RunMark {
  time: number
  price: number | null
  side: 'buy' | 'sell' | null
  text: string
  color: string
  boxed: boolean
}

/** Cómo escribe un gráfico los valores de una serie, en su eje, en la cruz y en su última marca.
 *  `step` es el menor cambio que se distingue (con 2 decimales, 0.01). */
export interface ValueFormat {
  format(value: number): string
  step: number
}

/** Una serie de líneas, con un valor (o null: hueco) por cada instante del gráfico. */
export interface Line {
  title: string
  color: string
  /** El fondo de su etiqueta del eje (el título y el último valor), si no es `color`. */
  labelColor?: string
  format: ValueFormat
  /** 0 = panel principal del gráfico; 1, 2… = paneles debajo, con su propia escala. */
  pane: number
  values: (number | null)[]
  /** Nunca se fusiona: la fusión pondría el extremo más lejano del cierre y la línea tiene que
   *  enseñar su mínimo. */
  unfused?: boolean
  /** Una referencia, no un dato del run (el hold): discontinua, fina y fuera de la escala
   *  automática, para que una referencia que se aleja no aplaste la curva del run. Si se sale de
   *  lo que se ve, se corta en el borde. */
  reference?: boolean
}

/** Una línea de un indicador sobre el precio, en su misma escala, con un valor por vela (null:
 *  aún sin él, en el calentamiento). */
export interface StudyLine {
  color: string
  /** Grosor, en píxeles. */
  width: number
  values: (number | null)[]
  /** Si se dibuja: una oculta (👁) sigue en el gráfico, con sus datos, sin pintarse. */
  visible: boolean
  /** En escalera, y cortada en cada null entre dos valores (las líneas del run, que tienen
   *  huecos sin posición) y antes de cada vela de `breaks` (gappedPoints). */
  steps?: boolean
  breaks?: number[]
}

/** Lo que va con las velas, un valor por vela y en su orden: por detrás de ellas y de los fills,
 *  las líneas de los indicadores, sin etiqueta en el eje y sin mover la escala automática (la dan
 *  las velas), y rellenos tenues entre dos líneas (las bandas de Bollinger; solo los que se ven).
 *  Debajo del precio, cada uno en su propio panel y con su escala: primero el volumen de cada
 *  vela, en barras de `colors`, con sus medias (`lines`) encima, que su escala automática incluye;
 *  luego el oscilador (el %B), con sus rayas de referencia en `levels`, que la suya incluye
 *  siempre; y, si se pide, la equity en el suyo, la última. Ocultos (`visible` a false), dejan su
 *  panel vacío, con su altura. */
export interface PriceStudies {
  lines: StudyLine[]
  fills: { color: string; upper: (number | null)[]; lower: (number | null)[] }[]
  oscillator: (StudyLine & { format: ValueFormat; levels: number[] }) | null
  volume: { colors: string[]; lines: StudyLine[]; format: ValueFormat; visible: boolean } | null
  /** La franja de la equity, la de más abajo, con su valor en el eje y
   *  su nombre (`title`); sin ella, null. Opcional: lo de antes no la trae. */
  equity?: (StudyLine & { format: ValueFormat; title: string }) | null
}

/** Un perfil TPO como lo calcula el servidor (panel/tpo.py): instantes en segundos UTC y filas
 *  desde la de abajo (0), cuyo precio es `base` × `row`. Cada marca es un tramo de 30 min: su
 *  número dentro del periodo (0, el primero) y sus filas más baja y más alta. */
export interface TpoProfile {
  start: number
  end: number
  /** Hasta dónde se pinta: el cierre de su periodo o, si el run lo corta, el final del run. Su
   *  fila más larga ocupa una parte de lo que va de `start` a `until`: de lo que dura de verdad. */
  until: number
  row: number
  base: number
  rows: number
  poc: number
  val: number
  vah: number
  openRow: number
  closeRow: number
  /** Los tramos del periodo entero: el color de cada uno va del rojo del 0 al azul del último. */
  slots: number
  /** Si tiene todos sus tramos: uno cortado por el run o con huecos se pinta con el POC y la VA
   *  discontinuos. */
  complete: boolean
  marks: { slot: number[]; low: number[]; high: number[] }
  /** Las uniones que caen dentro (segundos UTC): vacía, un periodo solo; si no, un perfil
   *  juntado (joins.ts). */
  joined: number[]
  /** Las filas más baja y más alta de su Initial Balance (solo por días), o null. */
  ib: [number, number] | null
  /** Los tramos seguidos de single prints (primera y última fila), de abajo arriba. */
  singles: [number, number][]
  /** Sus colas, vendedora (desde arriba) y compradora (desde abajo), o null. */
  tails: { sell: [number, number] | null; buy: [number, number] | null }
}

/** Un POC prolongado: desde el cierre de su perfil (`from`) hasta la vela que lo pisa (`to`; null,
 *  desnudo: hasta el borde derecho), en la banda de su fila, de `price` a `price` + `row`. */
export interface TpoPocLine {
  from: number
  to: number | null
  price: number
  row: number
}

/** El TPO sobre el precio, debajo de las velas: sus perfiles, cada uno desde su apertura, y sus
 *  POC prolongados. Mientras se ve, las velas van en gris y sin cuadrícula. */
export interface TpoDrawing {
  profiles: TpoProfile[]
  pocs: TpoPocLine[]
  visible: boolean
  /** La parte de su periodo que ocupa la fila más larga (WIDTH_SHARE; menos con el perfil de
   *  volumen al lado, TPO_BESIDE_SHARE). */
  width: number
  /** Lo que se enciende en sus ajustes, apagado de fábrica: el IB (solo en los perfiles de día,
   *  con `days`), los single prints y las colas. */
  ib: boolean
  singles: boolean
  tails: boolean
  /** Si sus perfiles son de días (o de días juntados): solo entonces llevan IB. */
  days: boolean
}

/** Un perfil de volumen ≈ como lo calcula el servidor (panel/volprofile.py): instantes en segundos
 *  UTC y filas desde la de abajo (0), cuyo precio es `base` × `row`, con el volumen de cada una en
 *  `volumes` (BTC). */
export interface VolumeProfileShape {
  start: number
  end: number
  /** Hasta dónde se pinta: el cierre de su periodo o, si el run lo corta, el final del run. Su
   *  fila más larga ocupa una parte de lo que va de `start` a `until`: de lo que dura de verdad. */
  until: number
  row: number
  base: number
  rows: number
  volumes: number[]
  poc: number
  val: number
  vah: number
  /** Si tiene todos sus minutos: uno cortado por el run o con huecos pinta su POC discontinuo. */
  complete: boolean
  /** Las uniones que caen dentro, como en el TPO. */
  joined: number[]
}

/** El perfil de volumen sobre el precio, debajo de las velas y encima del TPO: sus perfiles, cada
 *  uno desde la izquierda de su periodo (`side` 'left') o, con el TPO a la vista, pegado a su
 *  derecha ('right'), y sus POC prolongados. Mientras se ve, las velas van en gris. */
export interface VolumeProfileDrawing {
  profiles: VolumeProfileShape[]
  pocs: TpoPocLine[]
  visible: boolean
  side: 'left' | 'right'
}

/** Rango visible en posiciones de vela (0 = la primera); admite fracciones. Va del centro de la
 *  vela del borde izquierdo al de la del derecho: la vista llega media vela más allá. */
export interface BarRange {
  from: number
  to: number
}

/** Lo común a todos los gráficos: cursor y rango sincronizables, reinicio. */
export interface TimeChart {
  readonly element: HTMLElement
  /** Si el ratón está encima ahora (el gráfico de las flechas, Inicio y Fin). Uno que ya no está
   *  en la página, no. */
  hovered(): boolean
  /** Avisa del instante bajo la cruz (la apertura de su vela) y del precio bajo el ratón (null
   *  fuera del panel principal) mientras el ratón está encima (también si la vista se mueve bajo
   *  el ratón quieto), y con null al salir; no de lo que pone setCursor. */
  onCursor(cb: (time: number | null, price: number | null) => void): void
  /** Pone la cruz en la vela que abre en `time` (sin ella, ninguna); la línea horizontal, en
   *  `price` o, sin él, en el valor de esa vela. */
  setCursor(time: number | null, price?: number | null): void
  /** Sombrea tenue, detrás de las velas y en todos sus paneles, las posiciones de `range`
   *  (fraccionarias, de borde a borde); null la quita. */
  setBand(range: BarRange | null): void
  /** Avisa cuando la persona cambia el rango visible (no cuando lo cambia el código). */
  onRange(cb: (range: BarRange) => void): void
  /** Avisa cuando la persona amplía o reduce con Ctrl+rueda, que amplía igual los enlazados (🔗):
   *  `zoom` es lo que cambió el ancho de la vista (menos de 1, amplió). Antes que onRange. */
  onLinkedZoom(cb: (zoom: number) => void): void
  /** Avisa cuando la persona amplía a un tramo con Ctrl+arrastrar, cuya ventana de tiempo enseñan
   *  también los enlazados (🔗). Antes que onRange. */
  onSpanZoom(cb: () => void): void
  range(): BarRange | null
  setRange(range: BarRange): void
  /** Primer y último instante visibles, para conservar la vista al cambiar de marco. */
  visibleTimes(): [number, number] | null
  showTimes(from: number, to: number): void
  /** Todo el run a la vista y escala de precios automática. */
  reset(): void
  /** Escala de precios automática: en todos sus paneles. Apagarla deja quietos los precios que se
   *  ven; arrastrar el eje de precios también la apaga. Encenderla o apagarla acaba la vista
   *  libre. */
  autoScaled(): boolean
  setAutoScale(on: boolean): void
  /** Escala logarítmica en el panel principal (no en los de debajo). */
  logScale(): boolean
  setLogScale(on: boolean): void
  /** Avisa cuando puede haber cambiado la escala automática, la logarítmica o la vista libre, la
   *  cambie quien la cambie (estos métodos, o la persona en el eje de precios). */
  onScaleChange(cb: () => void): void
  /** Precios visibles en el panel principal: abajo y arriba. */
  visiblePrices(): [number, number] | null
  /** Cuántas velas caen en cada píxel (CSS) con la vista de ahora. La librería las fusiona cuando
   *  pasan del devicePixelRatio; la leyenda sigue dando la vela real bajo la cruz. */
  barsPerPixel(): number | null
  /** Vista libre (el modo volátil de old-research): Alt+rueda amplía tiempo y precio alrededor
   *  del cursor, apagando la escala que hubiera (AUTO o la manual de arrastrar el eje), que se
   *  guarda. Mover la vista sin Alt la devuelve (endFree); AUTO, reiniciar o arrastrar el eje
   *  salen de ella sin devolverla. */
  free(): boolean
  /** Sale de la vista libre devolviendo a cada panel la escala de precios de antes. */
  endFree(): void
  /** Avisa cuando la persona mueve la vista de este gráfico sin Alt (rueda o arrastre), lo que
   *  acaba la vista libre en todos. */
  onPlainMove(cb: () => void): void
  /** Marca los huecos de datos con una raya vertical discontinua, en todos sus paneles: `times`
   *  es la primera vela tras cada hueco, y la raya va en su borde con la anterior. */
  setGaps(times: number[]): void
  /** Marca la parada de un grid con una raya vertical sólida de `COLORS.markStop`, en todos sus
   *  paneles (Mk-1-b), por el centro de la vela que abre en cada uno de `times`. Vacío las quita. */
  setStops(times: number[]): void
  /** Las velas con raya de parada, para la prueba sin cabeza. */
  stopTimes(): number[]
  /** Las líneas verticales de los dibujos en los paneles de debajo de las velas (en el de las
   *  velas las pinta la librería): cada una en el instante de su vela, con su color y grosor. */
  setVerticals(lines: DrawnVertical[]): void
  /** Las de setVerticals y cuántas pintó cada panel de debajo (por su índice) en su último
   *  pintado, para la prueba sin cabeza. */
  verticals(): { lines: DrawnVertical[]; placed: Record<number, number> }
  /** Sombrea, detrás de las velas y en todos sus paneles, las velas marcadas como reconstruidas
   *  (cuáles, lo decide `reconstructedCandles` en shown.ts): cada tramo, en posiciones de vela de
   *  borde a borde. Vacío las quita. */
  setReconstructed(ranges: BarRange[]): void
  /** Quita el gráfico: su lienzo y lo que escuchaba en la ventana. Después ya no se puede usar. */
  dispose(): void
}

/** Lo que hizo el recorte de las velas (lwc/candlehalo.ts) en el último pintado, para la prueba
 *  sin cabeza y para medirlo: si está puesto (algún perfil a la vista), el espacio entre velas
 *  (px CSS), cuántas pinta juntas la librería de lejos (`factor`, 1 de cerca), cuántas velas miró,
 *  a cuántas de las que pinta la librería les puso el recorte (las juntas cuentan como una), en
 *  cuántos rectángulos, y el centro de cada una (la x de su centro y la y de la mitad de su cuerpo,
 *  en px del lienzo). `line`, el recorte de la línea del último precio (x, y, ancho, alto, en px
 *  del lienzo), vacío sin ella. */
export interface HaloState {
  on: boolean
  spacing: number
  factor: number
  looked: number
  painted: number
  rects: number
  centers: [number, number][]
  line: number[]
}

/** Lo que se pinta de una caja largo/corto además de la caja (lwc/positions.ts): de su entrada
 *  (`from`, segundos) a su final (`to`), su entrada, su stop y su liquidación, si el stop queda
 *  más allá (`beyond`) y los textos de la liquidación. */
export interface BoxOverlay {
  id: string
  side: 'long' | 'short'
  from: number
  to: number
  entry: number
  stop: number
  liquidation: number
  beyond: boolean
  liqText: string
  liqPercentText: string
}

/** Una línea vertical de dibujo fuera del panel de las velas: `time`, la apertura de la vela que
 *  la contiene. */
export interface DrawnVertical {
  time: number
  color: string
  width: number
  dashed: boolean
}

/** Lo que hizo la persona con un dibujo en un gesto: cómo estaba (null, no existía) y cómo quedó
 *  (null, lo borró). */
export interface DrawingEdit {
  id: string
  before: Drawing | null
  after: Drawing | null
}

/** Los dibujos sobre un gráfico de precio (lwc/drawings.ts, con lightweight-charts-drawing): pinta,
 *  coloca, selecciona y arrastra; lo que cambia la persona lo cuenta por gesto (onEdit). Lo que se
 *  le pone (setDrawings, upsert, remove) no se cuenta. */
export interface DrawingSurface {
  /** Pone todos los dibujos y da los que no puede pintar, con su porqué (no se pintan). */
  setDrawings(drawings: readonly Drawing[]): { drawing: Drawing; reason: string }[]
  /** Pone o cambia uno (uno que no puede pintar, nada). */
  upsert(drawing: Drawing): void
  remove(id: string): void
  /** Arma la herramienta `kind` (null: ninguna); con `keep`, se queda armada tras cada dibujo. */
  setTool(kind: string | null, keep: boolean): void
  tool(): string | null
  /** Los clics de la herramienta armada desde que se armó o se acabó el último dibujo. */
  placedPoints(): number
  /** Quita el dibujo a medias; la herramienta sigue armada. */
  cancelPending(): void
  selection(): readonly string[]
  /** Si el puntero está sobre el trazo, el texto o un punto de un dibujo (no sobre su relleno, que
   *  no se queda el ratón). */
  hovered(): boolean
  select(ids: readonly string[]): void
  onEdit(cb: (edits: DrawingEdit[]) => void): void
  /** Avisa cuando la persona empieza a mover un dibujo ya puesto (true: al moverse, no al pulsarlo)
   *  y cuando lo suelta (false). */
  onDrag(cb: (on: boolean) => void): void
  onTool(cb: (kind: string | null) => void): void
  /** Un clic con la herramienta armada. */
  onPoint(cb: () => void): void
  /** Un dibujo de texto pide su editor, en `x`, `y` del panel de las velas. */
  onTextEdit(cb: (id: string, x: number, y: number) => void): void
  /** Un aviso en el gráfico (los dibujos que no se pudieron pintar), con su detalle; '' lo quita. */
  setNotice(text: string, detail: string): void
  /** El elemento sobre el que se ponen el editor de texto y el aviso. */
  element(): HTMLElement
  /** El imán (débil o fuerte: pega el punto a la apertura, el máximo, el mínimo o el cierre). */
  setMagnet(mode: 'off' | 'weak' | 'strong'): void
  /** Hide all drawings: ocultos, no borrados (no se guarda en los dibujos). */
  setDrawingsVisible(on: boolean): void
  /** Lock all drawings: ninguno se mueve ni se borra, pero se seleccionan (no cambia el modelo). */
  setLockAll(on: boolean): void
  /** Cambia lo seleccionado. */
  onSelection(cb: (ids: readonly string[]) => void): void
  /** Los textos de las etiquetas de las cajas (los números del servidor): `text(id, label)` da el
   *  de la etiqueta `label` ('position-target', 'position-stop', 'position-middle') de la caja `id`,
   *  o undefined para dejar el de la librería. */
  setBoxLabels(text: (id: string, label: string) => string | undefined): void
  /** Lo que se pinta de las cajas además de ellas: la liquidación, el caso rojo, el borde. */
  setBoxes(boxes: BoxOverlay[]): void
  /** Los avisos de liquidación fuera de la vista pintados la última vez (la prueba). */
  boxEdges(): string[]
  /** El instante y el precio bajo el punto `x`, `y` de la ventana, si cae en el panel de las velas (no
   *  en sus ejes ni en las franjas de debajo); null fuera de él o sin velas. */
  pointAt(x: number, y: number): Point | null
  /** Lo mismo a `fx`, `fy` del panel de las velas, en fracciones desde su esquina de arriba a la
   *  izquierda. */
  pointIn(fx: number, fy: number): Point | null
  /** Cuánto precio ocupan `px` píxeles junto a `price`; null sin escala aún. */
  priceIn(px: number, price: number): number | null
  /** Cuántas velas ocupan `px` píxeles (una como mínimo). */
  barsIn(px: number): number
  /** La vela (su puesto) en que se pinta el instante `t` (ms): la que lo contiene, así que en un hueco
   *  de datos es la de antes. Null sin velas. */
  barOf(t: number): number | null
  /** Si se ve algún trozo de `drawing` en el panel de las velas: en tiempo, en precio y en la parte del
   *  panel que está en la ventana. */
  sees(drawing: Drawing): boolean
  /** Avisa, una vez por fotograma como mucho, cuando puede haber cambiado lo que se ve: el gráfico se
   *  repinta, la página se mueve, su panel sale o se va. */
  onView(cb: () => void): void
  /** Un clic (sin Ctrl ni herramienta armada) en el lienzo: también en vacío. */
  onPress(cb: () => void): void
  /** Quita uno que no es del almacén (la regla, que no se guarda), sin contarlo. */
  discard(id: string): void
  /** Cómo se pinta: lo que necesita la prueba sin cabeza (cuántos tiene la librería, y cuáles). */
  painted(): string[]
  dispose(): void
}

export interface PriceChart extends TimeChart {
  /** Sus dibujos (DrawingSurface). */
  drawings(): DrawingSurface
  setData(candles: Candle[], markers: Marker[], levels: number[], studies: PriceStudies): void
  /** Cambia solo los fills, con las velas que ya tiene (el contorno de la liquidación, que se oculta
   *  con las marcas). */
  setFills(markers: Marker[]): void
  /** Cambia solo los indicadores, con las velas que ya tiene (las de su último setData). */
  setStudies(studies: PriceStudies): void
  /** Vela bajo el cursor (también si la puso otro gráfico con setCursor), para la leyenda. */
  onCandle(cb: (candle: Candle | null) => void): void
  /** Dónde empiezan los paneles de debajo, el del volumen y el del oscilador (el %B), en píxeles
   *  desde arriba del gráfico; null sin él. Para poner encima su fila de la leyenda. */
  studyPaneTops(): { volume: number | null; oscillator: number | null }
  /** La altura en píxeles que mide ahora el panel del volumen, la del oscilador y la de la franja
   *  de la equity; null, sin él. */
  studyPaneHeights(): { volume: number | null; oscillator: number | null; equity: number | null }
  /** La altura en píxeles que se les dio, también a uno que no está; sin ella, la de fábrica. Solo
   *  la cambian setStudyPaneHeights y la persona (onPaneResize). */
  keptStudyPaneHeights(): { volume?: number; oscillator?: number; equity?: number }
  /** Pone a esos paneles esas alturas (sin una, la de fábrica): ahora a los que están y, al
   *  ponerlos, a los que no. */
  setStudyPaneHeights(heights: { volume?: number; oscillator?: number; equity?: number }): void
  /** Si comparte su columna, a lo alto, con otro gráfico (Hd-28a): entonces, si no cabe entero,
   *  sus paneles de debajo ceden antes que las velas, hasta un suelo (fitPaneHeights). */
  setSqueezed(on: boolean): void
  /** Avisa cuando la persona cambia la altura de los paneles, ya apuntada en keptStudyPaneHeights:
   *  al soltar un separador que movió (cambia solo los dos paneles junto a él) o con su doble clic
   *  (vuelven todos a la de fábrica). */
  onPaneResize(cb: () => void): void
  /** El ancho del área de las velas, sin el eje de precios (0 mientras no tiene tamaño). Para que
   *  la leyenda no se meta bajo el eje. */
  candlesWidth(): number
  /** Si lo que pinta ya tiene el ancho de su elemento: al cambiar este, la librería reparte el nuevo
   *  un poco después (y onPaneLayout avisa otra vez), y hasta entonces candlesWidth es el de antes. */
  settled(): boolean
  /** El alto del panel de las velas, sin las franjas de debajo (0 mientras no tiene tamaño). */
  candlesHeight(): number
  /** Avisa cuando puede haber cambiado studyPaneTops o candlesWidth: al cambiar el tamaño del
   *  gráfico o el ancho de su eje de precios, al arrastrar el separador de los paneles (la librería
   *  no lo avisa) o al poner o quitar uno. */
  onPaneLayout(cb: () => void): void
  /** Rodea con un anillo las velas que abren en `times` (las de los fills de una fila del panel de
   *  trades); vacío, los quita. Se quedan aunque cambien los datos: quien los pone los rehace. */
  setRings(times: number[]): void
  /** Las velas con anillo, para la prueba sin cabeza. */
  ringTimes(): number[]
  /** Pone las marcas del run (vacío: ninguna). Se quedan aunque cambien los datos: quien las pone
   *  las rehace. */
  setMarks(marks: RunMark[]): void
  /** Las marcas que colocó la última vez (las de sus velas), para la prueba sin cabeza. */
  drawnMarks(): RunMark[]
  /** Las velas de los triángulos con contorno (el de la liquidación), para la prueba sin cabeza. */
  outlinedFills(): number[]
  /** Dónde pone la librería `price` en el panel principal (px CSS desde su borde de arriba; null si
   *  no puede), lo mismo que usa fills.ts para la punta de un triángulo, para la prueba sin cabeza. */
  priceToY(price: number): number | null
  /** Pone el TPO (null: lo quita). */
  setTpo(tpo: TpoDrawing | null): void
  /** Pone el perfil de volumen (null: lo quita). */
  setVolumeProfile(profile: VolumeProfileDrawing | null): void
  /** Avisa cuando cambian las filas (en $) de los perfiles de volumen a la vista, como onTpoRows. */
  onVolumeRows(cb: (rows: number[]) => void): void
  /** Lo que pinta el perfil de volumen, para la prueba sin cabeza y para medirlo: cuántos perfiles
   *  tiene y cuántos se ven, las filas a la vista, cuántos POC prolongados se ven, a qué lado de
   *  su periodo va, de dónde a dónde va la fila más larga del último perfil (px CSS; null si no
   *  se pintó), dónde caen las líneas de periodo pintadas (VpA; px CSS) y en qué instante (s UTC),
   *  el ancho del lienzo (px CSS) y lo que tardó el último pintado, en ms. */
  volumeProfileState(): {
    profiles: number
    drawn: number
    rows: number[]
    pocs: number
    side: string
    last: [number, number] | null
    lines: number[]
    lineTimes: number[]
    width: number
    paintMs: number
  }
  /** Avisa cuando cambian las filas (en $, de menor a mayor) de los perfiles TPO a la vista, para
   *  la leyenda ("row 10–20 $"). Sin ninguno a la vista, las de todos. */
  onTpoRows(cb: (rows: number[]) => void): void
  /** Lo que pinta el TPO, para la prueba sin cabeza y para medirlo: cuántos perfiles tiene, qué
   *  parte de su periodo ocupa su fila más larga (TpoDrawing.width) y cuántos se ven, si van en
   *  letras o en bloques, las filas a la vista, cuántos POC prolongados se ven, si las velas van
   *  en gris y la cuadrícula a la vista, el color de la línea del último precio
   *  (`priceLineColor`; vacío, el de la última vela), lo que tardó el último pintado y el más
   *  lento, en ms, y lo que hizo el recorte de las velas (HaloState). */
  tpoState(): {
    profiles: number
    share: number
    drawn: number
    letters: boolean
    rows: number[]
    pocs: number
    gray: boolean
    grid: boolean
    priceLineColor: string
    paintMs: number
    slowestMs: number
    halo: HaloState
  }
  /** Lo que tiene la librería de los indicadores, para la prueba sin cabeza: cada línea, en el
   *  orden de `PriceStudies.lines`, con su color, su grosor, su valor en cada vela (null: sin
   *  él), su puesto al pintar el panel (`order`: 0, la del fondo) y si se ve; el color de cada
   *  relleno; el volumen, con su valor y su color en cada vela, el modo de su escala (el de
   *  PriceScaleMode de la librería: 0, lineal; 1, log), su puesto en su panel, su panel, si se ve
   *  y sus medias, como las líneas; el oscilador, con su color, su valor en cada vela, sus rayas,
   *  su panel, su modo y si se ve, y cuántos paneles tiene el gráfico. */
  studyData(): {
    lines: {
      color: string
      width: number
      values: (number | null)[]
      order: number
      visible: boolean
    }[]
    fills: string[]
    volume: {
      values: (number | null)[]
      colors: (string | null)[]
      mode: number
      order: number
      pane: number
      visible: boolean
      lines: {
        color: string
        width: number
        values: (number | null)[]
        order: number
        visible: boolean
      }[]
    } | null
    oscillator: {
      color: string
      values: (number | null)[]
      levels: number[]
      pane: number
      mode: number
      visible: boolean
    } | null
    panes: number
  }
}

export interface LineChart extends TimeChart {
  setData(times: number[], lines: Line[]): void
  /** Valores bajo el cursor, en el orden de las líneas, y su instante; null sin cursor. */
  onValues(cb: (values: (number | null)[] | null, time: number | null) => void): void
  /** El factor de fusión que tiene cada línea en la librería, en su orden (undefined: el de por
   *  defecto, que fusiona). Para la prueba sin cabeza. */
  conflationFactors(): (number | undefined)[]
  /** El modo de la escala de precios de cada panel, en su orden (el de PriceScaleMode de la
   *  librería: 0, lineal; 1, log). Para la prueba sin cabeza. */
  paneModes(): number[]
}

export { createLineChart, createPriceChart } from './lwc'
