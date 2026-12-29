// Un gráfico de precio con lo suyo: su leyenda; su escala y sus interruptores de sincronía ✛ y 🔗;
// su marco; lo que enseña (su Shown) y su carga. No sabe de los otros gráficos: main.ts los crea (el
// principal, con la equity pegada), los carga, los coloca en la sección Chart (chartsection.ts) y
// los sincroniza con sync.ts. Puede haber varios, y cada uno tiene siempre su marco.
// Sus botones (los marcos, LOG, AUTO, ✛ y 🔗) están en la fila de la sección, que manda
// sobre el activo: aquí, solo su estado.

import type { TpoData, VolumeProfileData } from './api'
import {
  type Candle,
  createPriceChart,
  type Marker,
  type PriceChart,
  type PriceStudies,
  type TimeChart,
  type VolumeProfileDrawing,
} from './charts'
import { LOWER_PANE_HEIGHT } from './charts/panes'
import type { TimeAxis } from './charts/timeaxis'
import { tooSoon } from './closing'
import { freeButton } from './controls'
import { button, host } from './dom'
import { setHelp } from './help'
import { rising } from './indicators'
import { onJoinsChange } from './joins'
import { k, keyText } from './keys'
import { type LegendRoom, STRIP_TOP, stripFit, studiesWidth, wordsOf } from './legendfit'
import { lightOnHover } from './legendhover'
import { type LegendAlert, priceNotes } from './legendnotes'
import {
  candleWords,
  chartFormat,
  fillsLegend,
  legend,
  ohlcv,
  stopReason,
  volumeAxisFormat,
} from './legends'
import { createLegendShell, type LegendTitle } from './legendshell'
import { liquidationFills, runMarks, stopTimes } from './marks'
import { priceMinimum, squeezedMinimum } from './pageheight'
import { closePopover, closePopoverIn, togglePopover } from './popover'
import { type ChartState, keptLegend, legendChoice, type PaneHeights } from './saved'
import {
  candleOfFill,
  type FillRef,
  marksSeen,
  PRICE,
  reconstructedRanges,
  type Shown,
  sideOf,
  studySeen,
  withStudies,
  withTpo,
  withVolumeProfile,
} from './shown'
import { type Study, volumeEmaStudies } from './studies'
import { createStudyLegend } from './studylegend'
import { liveStudies, onStudiesChange } from './studyoptions'
import type { SyncGroup } from './sync'
import { COLORS } from './theme'
import { TIMEFRAMES, type Timeframe, tfSeconds } from './timeframes'
import {
  emptyTpoDrawing,
  periodIn,
  type TpoPeriod,
  type TpoRequest,
  tpoDrawing,
  tpoKey,
  tpoShown,
} from './tpo'
import { type VolumeRequest, volumeDrawing, volumeKey, volumeShown } from './vprofile'

setHelp('chart:tf', {
  title: `Timeframe (${k('chart.smallerTf')} ${k('chart.largerTf')})`,
  text: 'Cuánto abarca cada vela (1w: de lunes a lunes, 00:00 UTC).',
  blocks: [
    {
      title: 'Qué hace',
      rows: [
        ['1m … 1w', 'resaltado, el que enseña; cada gráfico, el suyo'],
        [`${k('chart.smallerTf')} ${k('chart.largerTf')}`, 'cambian el del gráfico activo'],
        [k('chart.new'), 'abre otro en el mismo'],
      ],
    },
  ],
  warn: 'Con demasiadas velas no se carga, y se queda el que había.',
})

setHelp('chart:close', {
  title: `Close chart (${k('chart.close')})`,
  text: 'Cierra este gráfico; los demás se reparten su sitio.',
  blocks: [
    {
      title: 'Cómo',
      rows: [
        [k('chart.close'), 'cierra el activo'],
        ['el primero', 'el siguiente pasa a ser el principal, con Equity y Trades'],
        ['otro activo', 'lo sigue siendo'],
      ],
    },
  ],
})

/** Lo que deja la leyenda entre ella y el eje de precios, en píxeles. */
const LEGEND_MARGIN = 6
/** El sitio de la ✕ del gráfico, entre la leyenda y el eje de precios: lo que mide y su margen
 *  (`.chart-close`, en style.css), en píxeles. */
const CLOSE_ROOM = 24
/** Lo que miden un icono de la leyenda, el hueco que los separa del texto de su fila y los tres con ese
 *  hueco (`--controls`, en style.css), en píxeles. */
const LEGEND_ICON = 16
const LEGEND_GAP = 6
const LEGEND_CONTROLS = LEGEND_GAP + 3 * LEGEND_ICON + 2
/** Los caracteres del texto con que se mide su letra (`.legend-probe`, en style.css). */
const PROBE_CHARS = 40
/** Lo que se mueve el ratón entre apretar y soltar sin que deje de ser un clic. */
const CLICK_SLOP = 4

/** Una carga en curso: la señal que aborta su petición y si ya la sustituyó otra. */
export interface Load {
  signal: AbortSignal
  stale(): boolean
}

export interface PricePanel {
  /** El de su panel: 'price' el principal; 'price-2'… los añadidos. */
  readonly id: string
  readonly chart: PriceChart
  /** El contenido de su panel: el gráfico con la leyenda y los botones encima. */
  readonly element: HTMLElement
  /** Lo que necesita sync.ts: el gráfico, lo pegado a él, sus velas y sus interruptores. */
  readonly group: SyncGroup
  /** Lo que enseña; null hasta que acaba bien su primera carga. */
  shown(): Shown | null
  /** La vela bajo la cruz (su apertura), para copiarla; null sin cruz. */
  cursorTime(): number | null
  /** Su marco: el que se le pidió al crearlo o el último que cargó bien. Null solo en el principal
   *  hasta abrir el primer run, que le da el suyo. */
  tf(): Timeframe | null
  /** Le pone el marco: solo lo apunta y lo enseña en sus botones; cargarlo es cosa de quien
   *  llama. */
  setTf(tf: Timeframe): void
  /** Empieza una carga y descarta la anterior: su petición se aborta y lo que traiga no se
   *  pinta. */
  startLoad(): Load
  /** Pinta `next` (con los niveles del grid) y lo da por visto. La vista no la toca: keepView. */
  draw(next: Shown, levels: number[]): void
  /** Lo que se guarda de él (saved.ts), salvo el marco: tf(). */
  state(): Omit<ChartState, 'tf'>
  /** Le pone un estado guardado: los interruptores, LOG, lo elegido para su leyenda y, tras su
   *  próxima carga, AUTO (antes, la carga la encendería). El marco, con setTf. */
  restore(state: Omit<ChartState, 'tf'>): void
  /** El espacio de trabajo se acaba de guardar con él así (`state`): no cambia nada a la vista. */
  saved(state: Pick<ChartState, 'legend' | 'folded'>): void
  /** Rodea con un anillo las velas de los fills `refs` (los de la fila elegida en el panel de
   *  trades), tal como las manda /chart, y los conserva al cambiar de marco; vacío, los quita. */
  mark(refs: FillRef[]): void
  /** Abre o cierra su lista de indicadores (Alt+I), colgada de `anchor`: el botón "ƒx Indicators"
   *  de la fila de la sección. */
  toggleAddList(anchor: HTMLElement): void
  /** Cambia su ✛ o su 🔗, como lo haría su botón, y lo dice (onToggle). */
  toggleSync(name: 'cross' | 'link'): void
  /** Pone o quita su franja de la equity (MC-1 = c), y lo dice (onToggle). */
  toggleEquity(): void
  /** La primera línea de su leyenda (con dos o más gráficos: "Chart 3 · 15m") y, tenue, en qué
   *  difiere de lo de fábrica (MC-3: "linear", "unlinked"…). */
  setTitle(title: LegendTitle): void
  /** Abre o recoge su leyenda (Space v h), como su botón, y lo dice (onToggle). */
  toggleLegend(): void
  /** Si su leyenda está recogida, si lo que hace es lo automático (sin que ella haya elegido) y el
   *  aviso más grave de la vela que dice, con la apertura de esa vela (null, sin ninguno). */
  legend(): {
    collapsed: boolean
    automatic: boolean
    cover: number
    alert: { kind: LegendAlert; time: number } | null
  }
  /** Se empieza o se acaba de dibujar en la sección: que su leyenda se apague, o vuelva a mirar qué
   *  fila señala el ratón. */
  drawingChanged(): void
  /** El alto mínimo de su panel (Hd-20, priceMinimum): con los paneles de indicadores puestos,
   *  cada uno con el alto que se le dio (o el de fábrica), no el que mide ahora. Con `squeezed`,
   *  el suelo de cuando comparte su columna con otro Chart (Hd-28a, squeezedMinimum). */
  minimumHeight(squeezed?: boolean): number
  /** Aborta su carga y quita el gráfico. */
  dispose(): void
}

export interface PricePanelOptions {
  id: string
  /** Los gráficos con sus mismas velas que lo siguen siempre (la equity del principal). */
  glued?: TimeChart[]
  /** Su marco al nacer; sin él (el principal), el que le dé el primer run. */
  tf?: Timeframe | null
  /** La persona elige otro marco en sus botones. */
  onPickTf(tf: Timeframe): void
  /** La persona cambia su ✛, su 🔗, abre o recoge su leyenda o cambia la altura de sus franjas. */
  onToggle(name: 'cross' | 'link' | 'legend' | 'heights' | 'equity'): void
  /** La persona lo cierra con su ✕, que solo está con dos o más gráficos. */
  onClose(): void
  /** El TPO del run que se ve, como lo pide `request`. Si falla, quien lo da lo dice; aquí, el TPO
   *  se queda sin perfiles. */
  tpoData(request: TpoRequest): Promise<TpoData>
  /** El perfil de volumen del run que se ve, como `tpoData`. */
  volumeProfileData(request: VolumeRequest): Promise<VolumeProfileData>
  /** Si se está dibujando en la sección (DrawingsController.drawing). */
  drawing(): boolean
  /** Si el último clic se apretó dibujando (DrawingsController.drewOnPress). */
  drewOnPress(): boolean
  /** Las uniones de los perfiles de `period` del instrumento del run que se ve (joins.ts). */
  joins(period: TpoPeriod): readonly number[]
}

export function createPricePanel(o: PricePanelOptions): PricePanel {
  const chart = createPriceChart(chartFormat(PRICE))
  // La leyenda: el título, la línea de la vela, las filas de los indicadores con el botón que la
  // recoge (legendshell.ts) y las notas (fills, avisos, densidad). La vela y las notas se reescriben
  // con cada movimiento de la cruz; las filas se quedan (studylegend.ts), para que sus controles no
  // salten ni pierdan el ratón.
  const candleLegend = legend()
  const candleLine = document.createElement('div')
  candleLine.className = 'legend-candle legend-row'
  const shell = createLegendShell(o.id, candleLegend, {
    onChoose: () => o.onToggle('legend'),
    toggleList: (anchor, otherwise) => studyLegend.toggleList(anchor, otherwise),
    closeList: () => studyLegend.closeList(),
  })
  const studyLegend = createStudyLegend(shell.foot)
  /** Un texto que no se ve, para medir la letra de la leyenda (monoespaciada). */
  const probe = document.createElement('div')
  probe.className = 'legend-probe'
  candleLegend.append(shell.title, candleLine, studyLegend.element, shell.notes, probe)
  const close = closeChartButton(o.onClose)
  // Las filas del volumen y del %B, encima de sus paneles: unos píxeles por debajo de su borde. Y
  // la leyenda, sin pasar del área de las velas: ni bajo el eje de precios ni bajo el gráfico de al
  // lado.
  chart.onPaneLayout(() => {
    const { volume, oscillator } = chart.studyPaneTops()
    // Las alturas son desde arriba del gráfico, que empieza bajo la fila de marcos.
    const shift = chart.element.offsetTop - candleLegend.offsetTop + STRIP_TOP
    const below = (top: number | null) => (top === null ? null : top + shift)
    studyLegend.placeInPanes({ volume: below(volume), percentB: below(oscillator) })
    fitAcross()
    laidOut = true
    fitLegend()
  })
  /** El ancho de la leyenda y el sitio de la ✕ del gráfico, junto al eje de precios. */
  const fitAcross = () => {
    const pane = chart.candlesWidth()
    const room = LEGEND_MARGIN + (close.hidden ? 0 : CLOSE_ROOM)
    const width = pane - candleLegend.offsetLeft - room
    candleLegend.style.width = width > 0 ? `${width}px` : ''
    candleLegend.style.setProperty('--studies-width', `${studiesRoom()}px`)
    close.style.left = `${Math.max(0, pane - CLOSE_ROOM)}px`
  }
  /** Lo que tiene una fila para su texto: el relleno sale 4 px por la izquierda (style.css). */
  const rowRoom = () => candleLegend.clientWidth - 4
  /** Y una de los indicadores de encima de las velas, hasta la columna de sus iconos. */
  const studiesRoom = () =>
    studiesWidth({
      pane: chart.candlesWidth(),
      left: candleLegend.offsetLeft,
      width: rowRoom(),
      gap: LEGEND_GAP,
      controls: LEGEND_CONTROLS,
    })
  /** El sitio que tiene la leyenda (legendfit.ts), medido ahora. */
  const legendRoom = (): LegendRoom => {
    const pane = { width: chart.candlesWidth(), height: chart.candlesHeight() }
    const letter = probe.getBoundingClientRect()
    return {
      width: rowRoom(),
      studies: studiesRoom(),
      height: chart.element.offsetTop + pane.height - candleLegend.offsetTop,
      pane,
      chart: chart.element.clientHeight,
      ch: letter.width / PROBE_CHARS,
      line: letter.height,
      icon: LEGEND_ICON,
      controls: LEGEND_CONTROLS,
    }
  }
  /** Si los paneles de lo último pintado ya tienen su sitio: antes, las filas del volumen y del %B
   *  aún contarían con las de encima de las velas. */
  let laidOut = false
  /** Lo que miden la vela y el título, que solo cambian al cargar y con los gráficos que haya. */
  let candleWidths: number[] = []
  let titleWidths: number[] | null = null
  /** Mira si la leyenda se abre o se recoge sola, qué cede si no cabe, y si la fila de una franja se
   *  sale de ella (legendshell.ts). */
  const fitLegend = () => {
    if (!shown || !laidOut || !chart.settled()) return
    const room = legendRoom()
    const { studyConfig, runId, tf, tpo, vprofile } = shown
    const size = [chart.element.clientWidth, chart.element.clientHeight, room.pane.height]
    shell.fit({
      text: { title: titleWidths, candle: candleWidths, studies: studyLegend.words() },
      room,
      run: runId,
      key: JSON.stringify([tf, size, studyConfig, tpo !== null, vprofile !== null]),
    })
    const strips = chart.studyPaneHeights()
    // El logo de TradingView va en la última: si su fila no le deja sitio, cede él (style.css).
    const lowest =
      strips.equity !== null ? null : strips.oscillator !== null ? 'percentB' : 'volume'
    element.dataset.logo = 'usual'
    studyLegend.fitStrips((id, words) => {
      const strip = (id === 'volume' ? strips.volume : strips.oscillator) ?? 0
      const fit = stripFit(words, room, strip, id === lowest)
      if (id === lowest) element.dataset.logo = fit.logo
      return fit.oneLine
    })
  }
  // La altura de sus franjas, si la persona las cambió (Alt-a), se guarda con él: la que guarda el
  // gráfico (keptStudyPaneHeights), que es la única.
  chart.onPaneResize(() => o.onToggle('heights'))
  /** La altura que se dio a sus franjas, para guardarla; sin ninguna, undefined. */
  const heights = (): PaneHeights | undefined => {
    const { volume, oscillator, equity } = chart.keptStudyPaneHeights()
    const kept: PaneHeights = {
      ...(volume !== undefined && { volume }),
      ...(oscillator !== undefined && { percentB: oscillator }),
      ...(equity !== undefined && { equity }),
    }
    return Object.keys(kept).length ? kept : undefined
  }
  // Log por defecto: con BTC de 2019 a hoy, es la escala que compara bien.
  chart.setLogScale(true)
  let shown: Shown | null = null
  let axis: TimeAxis | null = null
  let tf = o.tf ?? null
  let cursorTime: number | null = null
  let controller: AbortController | null = null
  const savedAuto = autoAfterDraw(chart)
  let candle: Candle | null = null
  /** Si la cruz de otro gráfico está en un instante sin vela de este (sync.ts, noCandle). */
  let noCandle = false
  /** La vela que dice la leyenda: la de debajo de la cruz o, sin cruz, la última. */
  const said = () => candle ?? (noCandle ? null : (shown?.candles.at(-1) ?? null))
  /** La escribe. Sin cruz, la última: llegar a los controles de la leyenda es sacar
   *  el ratón del gráfico, y la leyenda no puede vaciarse bajo él (como en TradingView). Sin
   *  cruz, sin el aviso de densidad: la última vela no es una elegida entre las de un píxel. Con
   *  la cruz de otro gráfico en un instante sin vela de este, ninguna: un "—" en la línea de la
   *  vela y en los valores, y sin notas. */
  const showLegend = () => {
    const c = said()
    candleLine.innerHTML = c ? ohlcv(c) : noCandle && shown ? '<span class="muted">—</span>' : ''
    studyLegend.showValues(c ? shown?.position.get(c.time) : undefined)
    if (!c || !shown) return shell.setNotes('', [])
    shell.setNotes(
      fillsLegend(shown.fills.get(c.time)),
      priceNotes(shown, c.time, candle ? chart.barsPerPixel() : null, stopReason),
    )
  }
  chart.onCandle((c) => {
    cursorTime = c?.time ?? null
    candle = c
    showLegend()
  })
  /** La última petición del TPO y la del perfil de volumen: lo que traiga otra anterior ya no se
   *  pinta. */
  let tpoTicket = 0
  let volumeTicket = 0
  /** Si el perfil de volumen pinta algún perfil: solo entonces el TPO le deja la derecha de su
   *  periodo. Puesto pero sin datos (sin velas de 1m, o si su petición falla), el TPO ocupa lo
   *  suyo, como solo (P6 de revisor-9). */
  let volumeDrawn = false
  /** Pone el perfil de volumen en el gráfico y rehace el TPO si cambia volumeDrawn. */
  const setVolume = (drawing: VolumeProfileDrawing | null) => {
    chart.setVolumeProfile(drawing)
    const drawn = (drawing?.visible ?? false) && (drawing?.profiles.length ?? 0) > 0
    if (drawn === volumeDrawn) return
    volumeDrawn = drawn
    showTpo()
  }
  /** Pone el TPO de lo que se ve, si está puesto: si aún no lo tiene con su periodo y su fila, lo
   *  pide (mientras llega, el de antes o ninguno, pero con las velas ya en gris). Si no está, lo
   *  quita. */
  const showTpo = () => {
    const config = shown?.studyConfig.tpo
    if (!shown || !config) {
      tpoTicket++
      chart.setTpo(null)
      return
    }
    const period = periodIn(config.period, shown.tf)
    const request = { period, row: config.row, joins: o.joins(period), tailRows: config.tailRows }
    const key = tpoKey(request)
    const visible = !shown.studyConfig.hidden.includes('tpo')
    const beside = volumeDrawn
    if (shown.tpo?.key === key) {
      chart.setTpo(tpoDrawing(shown.tpo, visible, config, beside))
      return
    }
    const before = shown.tpo && tpoDrawing(shown.tpo, visible, config, beside)
    chart.setTpo(before ?? emptyTpoDrawing(visible))
    const ticket = ++tpoTicket
    const { runId } = shown
    o.tpoData(request).then(
      (data) => {
        if (ticket !== tpoTicket || shown?.runId !== runId) return
        shown = withTpo(shown, tpoShown(data, key))
        studyLegend.setStudies(shown)
        fitLegend()
        showLegend()
        showTpo()
      },
      // Si falla, quien lo da (main.ts) ya lo dice en la barra; las velas vuelven a su color, si
      // nadie ha pedido otro después.
      () => {
        if (ticket === tpoTicket) chart.setTpo(null)
      },
    )
  }
  /** Pone el perfil de volumen de lo que se ve, como showTpo: a la derecha de su periodo si el TPO
   *  también se ve. */
  const showVolume = () => {
    const config = shown?.studyConfig.vprofile
    if (!shown || !config) {
      volumeTicket++
      setVolume(null)
      return
    }
    const period = periodIn(config.period, shown.tf)
    const request = { period, row: config.row, pocs: config.pocs, joins: o.joins(period) }
    const key = volumeKey(request)
    const visible = !shown.studyConfig.hidden.includes('vprofile')
    const beside = studySeen(shown, 'tpo')
    if (shown.vprofile?.key === key) {
      setVolume(volumeDrawing(shown.vprofile, visible, beside))
      return
    }
    const before = shown.vprofile && volumeDrawing(shown.vprofile, visible, beside)
    setVolume(before ?? { profiles: [], pocs: [], visible, side: 'left' })
    const ticket = ++volumeTicket
    const { runId } = shown
    o.volumeProfileData(request).then(
      (data) => {
        if (ticket !== volumeTicket || shown?.runId !== runId) return
        shown = withVolumeProfile(shown, volumeShown(data, key))
        studyLegend.setStudies(shown)
        fitLegend()
        showLegend()
        showVolume()
      },
      () => {
        if (ticket === volumeTicket) setVolume(null)
      },
    )
  }
  chart.onVolumeRows((rows) => {
    if (!shown?.vprofile || shown.vprofile.rows.join() === rows.join()) return
    shown = withVolumeProfile(shown, { ...shown.vprofile, rows })
    studyLegend.setStudies(shown)
    fitLegend()
    showLegend()
  })
  // Las filas de los perfiles a la vista, en su fila de la leyenda ("row 10–20 $").
  chart.onTpoRows((rows) => {
    if (!shown?.tpo || shown.tpo.rows.join() === rows.join()) return
    shown = withTpo(shown, { ...shown.tpo, rows })
    studyLegend.setStudies(shown)
    fitLegend()
    showLegend()
  })
  /** Las marcas del run de `view`, si se ven (el 👁 de "Marks"): sus pastillas, la raya de la
   *  parada y el contorno del triángulo de la liquidación; si no, ninguna. */
  const showMarks = (view: Shown) => {
    const events = marksSeen(view) ? view.events : []
    chart.setStops(stopTimes(events))
    chart.setMarks(runMarks(events, (n) => fillSide(view, n)))
  }
  // Poner, quitar o cambiar un indicador en la leyenda: con las mismas velas, sin pedirlas.
  const stopRestudying = onStudiesChange(() => {
    if (!shown) return
    const before = marksSeen(shown)
    shown = withStudies(shown, liveStudies())
    if (marksSeen(shown) !== before) {
      chart.setFills(fillMarkers(shown))
      showMarks(shown)
    }
    chart.setStudies(studiesOf(shown))
    studyLegend.setStudies(shown)
    hover.watch()
    showLegend()
    showTpo()
    showVolume()
  })
  // Juntar o partir perfiles (Alt++, Alt+−, en cualquier gráfico): los dos perfiles, de nuevo.
  const stopJoining = onJoinsChange(() => {
    showTpo()
    showVolume()
  })
  /** Los fills de la fila elegida en el panel de trades, que se rodean con cada carga. */
  let marked: FillRef[] = []
  const showRings = () => {
    const times = shown ? marked.map((ref) => candleOfFill(shown!, ref)) : []
    chart.setRings([...new Set(times.filter((t) => t !== null))])
  }
  // ✛ y 🔗, encendidos de fábrica.
  const sync = { cross: true, link: true }
  /** Si lleva la franja de la equity (MC-1 = c); de fábrica, no. */
  let equityStrip = false
  /** Lo que pinta con las velas de `view`: sus indicadores y, si la lleva, la equity. */
  const studiesOf = (view: Shown) => priceStudies(view, equityStrip)
  const element = host(chart.element, candleLegend, freeButton(chart), close)
  // Dentro de la sección: sin tira de botones abajo (style.css).
  element.classList.add('in-section')
  /** El fondo de la fila de la leyenda que señala el ratón (Ley-b). */
  const hover = lightOnHover(element, candleLegend, {
    drawing: o.drawing,
    overDrawing: () => chart.drawings().hovered(),
    changed: (line) => {
      studyLegend.setLit(line)
      shell.setLit(line)
    },
  })
  // Un clic en la línea recogida la abre. No recibe el ratón (legendhover.ts), así que se mira al
  // soltar: sin haber arrastrado, sin teclas (Shift+clic copia la vela), sin un dibujo debajo y sin ser
  // el que acaba un dibujo o quita la regla (ni su segundo clic, si es doble): al soltarlo, la línea ya
  // está encendida.
  let pressed: { x: number; y: number } | null = null
  element.addEventListener('pointerdown', (e) => (pressed = { x: e.clientX, y: e.clientY }), true)
  element.addEventListener('click', (e) => {
    const still = pressed && Math.hypot(e.clientX - pressed.x, e.clientY - pressed.y) < CLICK_SLOP
    const plain = !e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey
    const onButton = e.target instanceof Element && e.target.closest('button') !== null
    const line = shell.foot.classList
    if (!still || !plain || onButton || !shell.collapsed()) return
    if (o.drewOnPress() || e.detail > 1) return
    if (line.contains('lit') && !line.contains('see-through')) shell.toggle()
  })
  return {
    id: o.id,
    chart,
    element,
    group: {
      price: chart,
      glued: o.glued ?? [],
      axis: () => axis,
      cross: () => sync.cross,
      link: () => sync.link,
      noCandle: (on) => {
        if (on === noCandle) return
        noCandle = on
        // El "—" ocupa una línea y la vela podía ocupar varias: con su alto, las filas de debajo
        // no saltan.
        candleLine.style.minHeight = on ? `${candleLine.offsetHeight}px` : ''
        showLegend()
      },
    },
    shown: () => shown,
    cursorTime: () => cursorTime,
    tf: () => tf,
    setTf: (to) => {
      tf = to
    },
    startLoad: () => {
      controller?.abort()
      controller = new AbortController()
      const { signal } = controller
      return { signal, stale: () => signal.aborted }
    },
    draw: (next, levels) => {
      // El TPO y el perfil de volumen del mismo run se quedan (si su periodo no cambia con el
      // marco, no se vuelven a pedir).
      const same = shown?.runId === next.runId
      const keptTpo = same ? (shown?.tpo ?? null) : null
      const keptVolume = same ? (shown?.vprofile ?? null) : null
      const withKeptTpo = keptTpo ? withTpo(next, keptTpo) : next
      const view = keptVolume ? withVolumeProfile(withKeptTpo, keptVolume) : withKeptTpo
      shown = view
      candleWidths = candleWords(view)
      laidOut = false
      axis = { times: view.candles.map((c) => c.time), step: tfSeconds(view.tf) }
      // Una cruz puesta con los datos anteriores quedaría en otro instante que la de los demás.
      chart.setCursor(null)
      chart.setBand(null)
      chart.setData(view.candles, fillMarkers(view), levels, studiesOf(view))
      chart.setGaps([...view.gaps.keys()])
      showMarks(view)
      chart.setReconstructed(reconstructedRanges(view))
      studyLegend.setStudies(view)
      hover.watch()
      showTpo()
      showVolume()
      showLegend()
      showRings()
      savedAuto.drawn()
    },
    state: () => ({
      cross: sync.cross,
      link: sync.link,
      log: chart.logScale(),
      auto: chart.autoScaled(),
      ...keptLegend(shell.choice()),
      ...(heights() && { heights: heights() }),
      ...(equityStrip && { equity: true }),
    }),
    restore: (state) => {
      sync.cross = state.cross
      sync.link = state.link
      chart.setLogScale(state.log)
      savedAuto.set(state.auto)
      shell.setChoice(legendChoice(state))
      equityStrip = state.equity === true
      if (shown) chart.setStudies(studiesOf(shown))
      chart.setStudyPaneHeights({
        volume: state.heights?.volume,
        oscillator: state.heights?.percentB,
        equity: state.heights?.equity,
      })
    },
    saved: (state) => shell.setGiven(legendChoice(state)),
    mark: (refs) => {
      marked = refs
      showRings()
    },
    toggleAddList: studyLegend.toggleAddList,
    toggleEquity: () => {
      equityStrip = !equityStrip
      if (shown) chart.setStudies(studiesOf(shown))
      o.onToggle('equity')
    },
    toggleSync: (name) => {
      sync[name] = !sync[name]
      o.onToggle(name)
    },
    setTitle: (title) => {
      shell.setTitle(title)
      const text = title.chart === null ? null : (shell.title.textContent ?? '')
      titleWidths = text === null ? null : wordsOf(text)
      if (close.hidden !== (title.chart === null)) {
        close.hidden = title.chart === null
        fitAcross()
      }
      fitLegend()
    },
    toggleLegend: shell.toggle,
    legend: () => {
      const [kind, c] = [shell.alert(), said()]
      return {
        collapsed: shell.collapsed(),
        automatic: shell.choice() === null,
        cover: shell.cover(),
        alert: kind && c ? { kind, time: c.time } : null,
      }
    },
    drawingChanged: () => {
      shell.hideCard()
      hover.refresh()
    },
    minimumHeight: (squeezed = false) => {
      // Los que están puestos, y no los que ya se pintaron: con el mínimo sabido antes de crearlos,
      // no nacen en un gráfico más bajo para estirarse luego en proporción.
      const { volume, percentB } = liveStudies()
      const kept = chart.keptStudyPaneHeights()
      const lower = [
        ...(volume ? [kept.volume ?? LOWER_PANE_HEIGHT] : []),
        ...(percentB ? [kept.oscillator ?? LOWER_PANE_HEIGHT] : []),
        // La franja de la equity cuenta y cede como las demás (MC-1 = c), con el alto que se le dio.
        ...(equityStrip ? [kept.equity ?? LOWER_PANE_HEIGHT] : []),
      ]
      return (squeezed ? squeezedMinimum : priceMinimum)(lower)
    },
    dispose: () => {
      controller?.abort()
      stopRestudying()
      stopJoining()
      closePopoverIn(element)
      hover.stop()
      shell.dispose()
      chart.dispose()
    },
  }
}

/** Lo que pinta el gráfico de precio con las velas de `shown`: las líneas y rellenos de sus
 *  indicadores, el que va en su panel debajo y, si su configuración lo lleva, el volumen de cada
 *  vela en el color de su configuración para la vela (la plana, alcista), con sus medias; y, con
 *  `equity`, la franja de la equity, la curva del run en estas mismas velas. Lo oculto va sin
 *  pintarse y sin relleno. */
function priceStudies(
  { candles, studies, studyConfig, curve, series }: Shown,
  equity = false,
): PriceStudies {
  const line = curve.find((c) => c.column === 'equity')
  const equityValues = line && series[line.column]
  const onPrice = studies.filter((s) => s.pane === 'price')
  const below = studies.find((s) => s.pane === 'below')
  const lines = (of: Study[]) =>
    of.flatMap((s) =>
      s.lines.map(({ values }) => ({
        color: s.color,
        width: s.width,
        values,
        visible: !s.hidden,
        ...(s.steps && { steps: true, breaks: s.breaks ?? [] }),
      })),
    )
  const volume = studyConfig.volume
  return {
    lines: lines(onPrice),
    fills: onPrice.flatMap((s) => (s.fill && !s.hidden ? [s.fill] : [])),
    oscillator: below
      ? {
          color: below.color,
          width: below.width,
          values: below.lines[0].values,
          format: chartFormat(PRICE),
          levels: below.levels,
          visible: !below.hidden,
        }
      : null,
    volume: volume
      ? {
          colors: candles.map((c) => (rising(c) ? volume.up : volume.down)),
          lines: lines(volumeEmaStudies(studies)),
          format: volumeAxisFormat,
          visible: !studyConfig.hidden.includes('volume'),
        }
      : null,
    equity:
      equity && line && equityValues
        ? {
            color: line.color,
            width: 1,
            values: equityValues,
            visible: true,
            format: chartFormat(line.format),
            title: 'Equity',
          }
        : null,
  }
}

/** La ✕ de un gráfico, arriba a la derecha de sus
 *  velas: solo se ve con el ratón en él o con el foco (style.css), y solo está con dos o más (setTitle).
 *  Pulsarla no lo hace activo (`data-keeps-active`, controls.ts): el activo se queda en el suyo. Recién
 *  cerrado algo no cierra (closing.ts). */
function closeChartButton(onClose: () => void): HTMLButtonElement {
  const b = document.createElement('button')
  b.addEventListener('click', (e) => {
    if (!tooSoon(e)) onClose()
  })
  b.type = 'button'
  b.className = 'chart-close'
  b.hidden = true
  b.dataset.help = 'chart:close'
  b.dataset.keepsActive = ''
  b.setAttribute('aria-label', `Close chart (${keyText(k('chart.close'))})`)
  // Intro mantenido se repite, y el foco pasa a la ✕ del que queda: los cerraría uno tras otro.
  b.addEventListener('keydown', (e) => e.repeat && e.preventDefault())
  // Como ⤢: el ratón no le deja el foco, y un Intro pensado para otra cosa no la vuelve a pulsar.
  b.addEventListener('pointerdown', (e) => e.preventDefault())
  return b
}

/** Los triángulos de los fills de `view`; el de la liquidación, con su contorno si se ven las
 *  marcas. */
function fillMarkers(view: Shown): Marker[] {
  const liquidated = liquidationFills(marksSeen(view) ? view.events : [])
  return [...view.fills.values()].flat().map((f) => ({
    ...f,
    side: sideOf(f.side),
    ...(liquidated.has(f.fill) && { outline: COLORS.markLiq }),
  }))
}

/** El lado del fill `n` (su posición en fills.parquet) de `view`, si está en sus velas. */
function fillSide(view: Shown, n: number): 'buy' | 'sell' | undefined {
  for (const fills of view.fills.values()) {
    const found = fills.find((f) => f.fill === n)
    if (found) return sideOf(found.side)
  }
  return undefined
}

/** La fila de marcos, en la fila de la sección (Hd-19a = R2, Cayi, 2026-12-06: arriba, donde la
 *  tienen Binance y TradingView; MC-3: una, la del activo): los ocho, con el que enseña resaltado.
 *  Estrecha, cuando no caben, se pliegan en un botón con el que enseña ("4h ▾"), que abre la
 *  lista. */
export function tfPicker(pick: (tf: Timeframe) => void) {
  const element = document.createElement('div')
  element.className = 'tf-picker'
  const choices = document.createElement('span')
  choices.className = 'tf-choices'
  const buttons = TIMEFRAMES.map((tf) => button(tf, '', () => pick(tf)))
  choices.append(...buttons)
  let current: Timeframe | null = null
  /** La lista del botón plegado: los ocho, con una marca en el que enseña; elegir uno la cierra. */
  const list = () => {
    const items = document.createElement('div')
    items.className = 'popup-list'
    for (const tf of TIMEFRAMES) {
      const item = button(tf, '', () => {
        closePopover()
        pick(tf)
      })
      item.type = 'button'
      item.className = 'popup-item'
      item.setAttribute('aria-pressed', String(tf === current))
      items.append(item)
    }
    return items
  }
  const folded = button('', '', () =>
    togglePopover({ anchor: folded, label: 'Timeframe', content: [list()] }),
  )
  folded.className = 'tf-folded'
  for (const b of [...buttons, folded]) b.dataset.help = 'chart:tf'
  element.append(choices, folded)
  /** Lo que miden los ocho, medido la última vez que se vieron: plegados no se pueden medir. Es
   *  también el ancho que pide en la fila, que lo encoge si no cabe y entonces se pliega. */
  let needed = 0
  const fit = () => {
    // Detrás de otra pestaña no mide nada: se mira al volver a verse.
    if (element.clientWidth === 0) return
    if (!element.classList.contains('folded')) {
      needed = choices.offsetLeft + choices.offsetWidth
      element.style.flexBasis = `${needed}px`
    }
    element.classList.toggle('folded', needed > element.clientWidth)
  }
  const resized = new ResizeObserver(fit)
  resized.observe(element)
  return {
    element,
    /** Resalta `tf`, el marco que enseña (o, antes de su primera carga, el que se le pidió). */
    show: (tf: Timeframe | null) => {
      current = tf
      for (const b of buttons) {
        const on = b.textContent === tf
        b.classList.toggle('on', on)
        b.setAttribute('aria-pressed', String(on))
      }
      folded.textContent = tf ? `${tf} ▾` : '▾'
    },
    stop: () => resized.disconnect(),
  }
}

/** El AUTO guardado de `chart`, que se pone tras su próxima carga: antes, la carga lo encendería.
 *  `set` lo apunta y `drawn`, llamado tras pintar, lo pone una sola vez. */
export function autoAfterDraw(chart: TimeChart) {
  let auto: boolean | null = null
  return {
    set: (on: boolean) => {
      auto = on
    },
    drawn: () => {
      if (auto === false)
        // Cuando la vista ya está puesta (keepView, tras pintar): congela la escala que se ve.
        requestAnimationFrame(() => requestAnimationFrame(() => chart.setAutoScale(false)))
      auto = null
    },
  }
}

/** Conserva en `chart` la vista `view` (primer y último instante visibles) en lo que haya
 *  `candles`; sin `view`, o si no se solapan, enseña todas, como reiniciar.
 *
 *  Va después de pintar todos los gráficos sincronizados: uno que se pinta con el ratón encima
 *  reenvía su rango a los demás. */
export function keepView(chart: TimeChart, candles: Candle[], view: [number, number] | null) {
  const first = candles.at(0)?.time
  const last = candles.at(-1)?.time
  if (view && first !== undefined && last !== undefined && view[1] >= first && view[0] <= last)
    chart.showTimes(Math.max(view[0], first), Math.min(view[1], last))
  else chart.reset()
}
