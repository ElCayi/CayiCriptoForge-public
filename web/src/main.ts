// El panel: elegir un run y ver su precio con los fills y niveles, en uno o varios gráficos (hasta
// MAX_CHARTS), cada uno siempre en su marco (Hd-19), y su curva de equity debajo del principal, en
// el marco de este, con tiempo y cursor sincronizados (sync.ts). El run y los marcos de los
// gráficos van en la URL (?run=…&charts=1h,4h), así que compartir el enlace abre la misma vista; el
// que copia Alt+V lleva el run, el marco del principal y el tramo a la vista (&tf=…&view=…,
// viewlink.ts), sin los gráficos: el tramo se aplica al abrirlo y sale de la URL. La disposición
// y el estado de cada gráfico se guardan además en el navegador (saved.ts), y recargar reabre el
// panel como se dejó. Las métricas y los paneles explican qué son al pasar el ratón (help.ts); el
// ratón y el teclado de los gráficos, en controls.ts y keys.ts (el botón ? y Space ? los enseñan).

import {
  ApiError,
  type ChartData,
  type ChartEvent,
  getChart,
  getDataWarnings,
  getHelp,
  getRun,
  getServer,
  getTpo,
  getVolumeProfile,
  listRuns,
  type RunDetail,
  type TpoData,
  type VolumeProfileData,
} from './api'
import { setBarAlerts } from './baralert'
import { cachedIn } from './cache'
import { createChartRow } from './chartrow'
import { type BarRange, createLineChart, type TimeChart } from './charts'
import { createChartSection } from './chartsection'
import { markClosed } from './closing'
import { bindControls, controlsButton, scaleButtons } from './controls'
import {
  type Copied,
  chartText,
  copiedNotice,
  type DrawingsCopy,
  equityText,
  runText,
  tradesText,
  trialsText,
  withContextLine,
  withDrawings,
  withPositions,
} from './copytext'
import { host } from './dom'
import { drawingsServer } from './drawing/api'
import { createDrawBar } from './drawing/bar'
import { popupTop } from './drawing/barscroll'
import { Boxes } from './drawing/boxes'
import { DrawingsController, type MagnetMode, nextMagnet } from './drawing/controller'
import { type BoxNumbers, boxNotes } from './drawing/position'
import { createSelectedBar } from './drawing/selected'
import { formatSeconds, NO_QUOTE, plural } from './format'
import { inFullscreen, toggleFullscreen } from './fullscreen'
import { HELP_ON_HOVER, helpColumns, helpText, schemaKeys, setHelp } from './help'
import { joinsInRun, joinsOf, joinsStep, setJoins } from './joins'
import { k, keyText } from './keys'
import {
  candleText,
  chartFormat,
  curveValues,
  densityLegend,
  gapLegend,
  legend,
  reconstructedLegend,
} from './legends'
import { stopTimes } from './marks'
import {
  type ChartLayout,
  columnsOf,
  evenParts,
  familyStep,
  LAYOUTS,
  layoutIcon,
} from './multichart'
import { createOptionsMenu } from './options'
import { TAB_BAR } from './pageheight'
import { closePopover, closePopoverIfHidden, menuKeys, togglePopover } from './popover'
import { pref } from './prefs'
import { autoAfterDraw, createPricePanel, keepView, type Load, type PricePanel } from './pricepanel'
import { registerHelp, runHelp, runLabel, runPanel } from './runinfo'
import {
  forgetSaved,
  loadSaved,
  type OwnChartState,
  PANEL_IDS,
  type PanelId,
  type Saved,
  type SectionState,
  save,
  TABS_BEHIND,
  withNewPanels,
  withOwnTfs,
  withSection,
} from './saved'
import {
  type CurveColumn,
  candleOfFill,
  curveColumnsOf,
  curveOf,
  type FillRef,
  marksSeen,
  reconstructedRanges,
  runLineColumnsOf,
  type Shown,
  shownFrom,
  studySeen,
  withWarmupVolumes,
} from './shown'
import { siteHeader } from './site'
import { liveStudies, onStudiesChange, setQuoteCurrency } from './studyoptions'
import { createSync } from './sync'
import { TIMEFRAMES, type Timeframe, tfSeconds } from './timeframes'
import { type TpoRequest, tpoKey } from './tpo'
import { createTradesView, type Jumped } from './trades'
import { createTrialsView } from './trials'
import { chartsFromUrl, clipToRun, formatView, parseView, spanRange, visibleSpan } from './viewlink'
import { type VolumeRequest, volumeKey } from './vprofile'
import { createWorkspace, type PanelSpec } from './workspace'
import { addWorkspaceBlock } from './workspacemenu'

/** Cuántos gráficos de precio puede haber abiertos (decisión de Cayi, nov-2026). */
const MAX_CHARTS = 4

/** Lo que se guardó la última vez (saved.ts), leído antes de que nada lo sobrescriba; lo de antes
 *  de MC-0, con los gráficos en la sección (withSection). */
const stored = loadSaved()
const saved = stored && withSection(stored)

const root = document.querySelector<HTMLElement>('#app')!
root.innerHTML = `
  <div class="top">
    <header class="bar" aria-label="Lab">
      <select class="runs" data-help="bar:runs"></select>
      <button class="reset" data-help="bar:reset">Reset</button>
      <span class="messages">
        <span class="server" hidden></span>
        <span class="data-warnings"></span>
        <span class="status"></span>
        <span class="notice" role="status"></span>
        <span class="hint"></span>
      </span>
    </header>
  </div>
  <div class="dock"></div>
  <div class="shortcuts" hidden></div>`
const $ = <T extends HTMLElement>(selector: string) => root.querySelector<T>(selector)!
const site = siteHeader('lab')
$('.top').prepend(site.element)
const runSelect = $<HTMLSelectElement>('.runs')
const status = $('.status')
const notice = $('.notice')
const dataWarnings = $('.data-warnings')
const server = $('.server')

const sync = createSync()
/** Los gráficos de precio: el principal primero (está siempre, aunque su panel esté cerrado: la
 *  equity va pegada a él) y los añadidos, en el orden en que se abrieron. */
const panels: PricePanel[] = []
/** Que el espacio de trabajo vuelva a mirar el mínimo de los paneles (workspace.refit). El
 *  principal se crea antes que el espacio de trabajo: hasta entonces, nada. */
let refitWorkspace = () => {}
/** Los fills de la fila elegida en el panel de trades, que se rodean en todos los gráficos de
 *  precio: también en los que se abran después (`addPricePanel`). */
let marked: FillRef[] = []
/** El tramo de un salto al principal mientras no se ve (detrás de Trades, en su grupo): sin tamaño,
 *  la librería no toma la vista, así que se le pone al volver a verse él o la equity (reopened),
 *  sin cambiar de pestaña, que le quitaría la tabla a quien la mira. Otro salto, otro run u otro
 *  marco del principal lo olvidan. */
let pendingJump: BarRange | null = null
const equity = createLineChart()
const equityLegend = legend()
// Log de partida, como el precio (pricepanel.ts).
equity.setLogScale(true)
const equitySavedAuto = autoAfterDraw(equity)
/** Dónde está el ratón en la ventana: ahí se pega un dibujo (Ctrl+V). */
const mouseAt = { x: 0, y: 0 }
window.addEventListener(
  'pointermove',
  (e) => {
    mouseAt.x = e.clientX
    mouseAt.y = e.clientY
  },
  { capture: true, passive: true },
)
/** Los dibujos de la sección (Dib3): los del instrumento del run, en el espacio cargado. Se crea
 *  antes que el principal, que le da su superficie al nacer. */
const drawings = new DrawingsController(drawingsServer, {
  activate: (id) => section.activate(id),
  active: () => section.active(),
  pointer: () => {
    const under = panels.find((p) => p.chart.hovered())
    return under ? { chart: under.id, ...mouseAt } : null
  },
  run: () => run?.id ?? null,
  notify,
  joinsLoaded: (instrument, joins) => {
    for (const period of ['day', 'week', 'month'] as const)
      setJoins(instrument, period, joins[period] ?? [])
  },
})
setHelp('drawings:skipped', {
  title: 'Drawings not drawn',
  text:
    'Dibujos de este instrumento que el panel no sabe pintar (otra herramienta, otros puntos, un ' +
    'estilo roto). Se guardan igual y nunca se borran.',
  blocks: [{ title: 'Cuáles', text: 'al pasar el ratón, y en el ⧉ del gráfico.' }],
})
const main = addPricePanel('price', null, [equity])
/** Si lo último que se mandó (un clic, un arrastre) fue en la equity: los Alt+ van a ella y no al
 *  gráfico activo de la sección, que sigue con su borde. */
let equityCommanded = false
/** La sección Chart (MC-0): los gráficos de precio, en su rejilla, con el activo. */
const section = createChartSection({
  content: (id) => panelById(id).element,
  minimumOf: (id, squeezed) => panelById(id).minimumHeight(squeezed),
  changed: () => {
    showSyncButtons()
    workspace.refit()
    scheduleSave()
  },
  activated: () => {
    equityCommanded = false
    showRow()
  },
  squeezed: (ids) => {
    for (const p of panels) p.chart.setSqueezed(ids.has(p.id))
  },
})
/** El imán y "seguir dibujando" (barra-diseno.md §5): preferencias del navegador, apagadas de
 *  fábrica. Bloquear y ocultar todos son del espacio de trabajo (saved.ts). */
const magnetPref = pref<MagnetMode>('drawings:magnet', 'off', {
  accept: (v) => (v === 'off' || v === 'weak' || v === 'strong' ? v : undefined),
})
const stayPref = pref('drawings:stay', false)
drawings.setMagnet(magnetPref.get())
drawings.stepOf = (id) => {
  const tf = panelById(id).shown()?.tf ?? panelById(id).tf()
  return tf ? tfSeconds(tf) : null
}
/** La barra de dibujo, en la sección (drawing/bar.ts). */
const drawBar = createDrawBar(section.drawBar, {
  arm: (kind) => {
    if (kind === null) drawings.escapeAll()
    else drawTool(kind, false)
  },
  utility: (name) => drawUtility(name === 'magnet' ? 'magnetCycle' : name),
  state: () => {
    const s = drawings.summary()
    return {
      tool: s.tool === 'ruler' ? null : s.tool,
      magnet: s.magnet,
      stay: stayPref.get(),
      locked: s.locked,
      hidden: s.hiddenAll,
      ruler: s.tool === 'ruler' || s.ruler !== null,
    }
  },
  folded: () => workspace.refit(),
})
/** El dibujo seleccionado si hay uno solo y se ve, o null. */
const selectedDrawing = () => drawings.single()
/** La barrita del dibujo seleccionado (drawing/selected.ts). */
const selectedBar = createSelectedBar(section.element, {
  // Dibujando no se ve: sus botones no se podrían pulsar (el clic es del dibujo). Mientras se arrastra
  // uno, sí: la ficha de una caja da sus números.
  selected: () => (drawings.placing() ? null : selectedDrawing()),
  runs: () => [...runSelect.options].map((o) => o.value),
  opened: () => drawings.opened(),
  edit: (change, since) => {
    const id = since?.id ?? drawings.selection()[0]
    if (id) drawings.editDrawing(id, change, since?.mark)
  },
  remove: () => drawings.deleteSelected(),
  editText: () => {
    const [id] = drawings.selection()
    if (id) drawings.openText(id)
  },
  card: () => {
    const [id] = drawings.selection()
    return id ? boxes.card(id) : null
  },
})
/** Los números de las cajas largo/corto, de la ruta (drawing/boxes.ts). */
const boxes = new Boxes({
  fetch: async (query) => {
    const res = await fetch(`/api/position?${query}`)
    const body = await res.json().catch(() => ({}))
    if (!res.ok) throw new Error(typeof body?.detail === 'string' ? body.detail : res.statusText)
    return body as BoxNumbers
  },
  changed: () => {
    showBoxes()
    selectedBar.refresh()
  },
})
/** Las etiquetas y lo demás de las cajas, en todos los gráficos de la sección. */
function showBoxes() {
  const overlays = boxes.overlays()
  for (const p of panels) {
    const surface = p.chart.drawings()
    surface.setBoxLabels((id, label) => boxes.label(id, label))
    surface.setBoxes(overlays)
  }
}
drawings.onChange(() => {
  const drawing = drawings.drawing()
  if (section.element.classList.contains('drawing') !== drawing) {
    section.element.classList.toggle('drawing', drawing)
    for (const p of panels) p.drawingChanged()
  }
  boxes.sync(drawings.drawings(), drawings.summary().instrument)
  drawBar.refresh()
  selectedBar.refresh()
})
// Doble clic en un dibujo seleccionado que no es de texto: sus ajustes (los de texto, el editor).
section.element.addEventListener('dblclick', () => {
  const d = selectedDrawing()
  if (d && !['text', 'pin'].includes(d.tool)) selectedBar.settings()
})

/** Arma `kind` en todos los gráficos de la sección; con `sticky` o "Stay in drawing mode", se queda
 *  armada. Desde el leader o una Alt+, el primer clic elige el gráfico (la regla del activo). */
function drawTool(kind: string, sticky: boolean) {
  drawings.arm(kind, sticky || stayPref.get(), modeLabelHost())
  drawBar.used(kind)
  drawBar.refresh()
}

/** Dónde va la etiqueta del modo de dibujo (R6): sobre el gráfico activo. */
function modeLabelHost(): HTMLElement {
  return activePrice().chart.element.parentElement ?? document.body
}

/** Una utilidad de la barra de dibujo, por su botón o por su tecla. */
function drawUtility(
  name:
    | 'ruler'
    | 'magnet'
    | 'magnetStrong'
    | 'magnetCycle'
    | 'stay'
    | 'lockAll'
    | 'hideAll'
    | 'deleteAll',
) {
  const magnet = (mode: MagnetMode) => {
    magnetPref.set(mode)
    drawings.setMagnet(mode)
  }
  if (name === 'ruler') drawings.armRuler(modeLabelHost())
  else if (name === 'magnetCycle') magnet(nextMagnet(drawings.magnetMode()))
  else if (name === 'magnet') magnet(drawings.magnetMode() === 'weak' ? 'off' : 'weak')
  else if (name === 'magnetStrong') magnet(drawings.magnetMode() === 'strong' ? 'off' : 'strong')
  else if (name === 'stay') {
    stayPref.set(!stayPref.get())
    notify(`Stay in drawing mode ${stayPref.get() ? 'on' : 'off'}`)
  } else if (name === 'lockAll') {
    drawings.setLockAll(!drawings.lockedAll())
    scheduleSave()
  } else if (name === 'hideAll') {
    drawings.setHideAll(!drawings.hiddenAll())
    scheduleSave()
  } else if (name === 'deleteAll') askDeleteAll()
  drawBar.refresh()
}

/** Quita la pregunta de Delete drawings…, si está. */
let closeDeleteAll = () => {}

/** Delete drawings… (barra-diseno.md §1): con cuenta y confirmación; Ctrl+Z lo deshace entero. */
function askDeleteAll() {
  closeDeleteAll()
  const s = drawings.summary()
  const asked = drawings.deletable()
  const gone = asked.ids.length
  const where = workspaceBlock.loadedText()
  if (!s.instrument) return notify('Open a run to delete its drawings')
  if (!gone)
    return notify(s.locked ? 'All drawings are locked' : `No drawings of ${s.instrument} to delete`)
  const box = document.createElement('div')
  box.className = 'draw-confirm'
  box.setAttribute('role', 'alertdialog')
  const text = document.createElement('div')
  const kept = s.count - gone
  text.textContent =
    `Delete ${plural(gone, 'drawing')} of ${s.instrument} in workspace ` +
    `${where === 'none' ? 'Scratch' : where.replace(/ \(modified, •\)$/, '')}?` +
    (kept ? ` ${kept} locked stay.` : '') +
    ' Ctrl+Z brings them back.'
  const buttons = document.createElement('div')
  buttons.className = 'draw-confirm-buttons'
  const yes = document.createElement('button')
  yes.textContent = 'Delete'
  yes.addEventListener('click', () => {
    closeDeleteAll()
    drawings.deleteAll(asked)
  })
  const no = document.createElement('button')
  no.textContent = 'Cancel'
  no.addEventListener('click', () => closeDeleteAll())
  // Esc la cierra, tenga el foco quien lo tenga: mientras está abierta, no es de los dibujos (keys.ts).
  const onKey = (e: KeyboardEvent) => e.key === 'Escape' && closeDeleteAll()
  document.addEventListener('keydown', onKey)
  closeDeleteAll = () => {
    document.removeEventListener('keydown', onKey)
    box.remove()
  }
  buttons.append(yes, no)
  box.append(text, buttons)
  const at = section.drawBar.querySelector('[data-utility="deleteAll"]')?.getBoundingClientRect()
  box.style.left = `${Math.round((at?.right ?? 60) + 6)}px`
  document.body.append(box)
  // En una ventana baja, su botón está al pie: la pregunta, entera dentro.
  box.style.top = `${popupTop(at?.top ?? 120, box.offsetHeight, innerHeight)}px`
  yes.focus()
}

/** La fila de la sección (MC-3 = a): manda sobre el activo. */
const row = createChartRow({
  pickTf: (tf) => attempt(changeChartTf(activePrice(), tf)),
  indicators: (anchor) => activePrice().toggleAddList(anchor),
  log: () => activePrice().chart.setLogScale(!activePrice().chart.logScale()),
  auto: () => activePrice().chart.setAutoScale(!activePrice().chart.autoScaled()),
  cross: () => activePrice().toggleSync('cross'),
  link: () => activePrice().toggleSync('link'),
  equity: () => activePrice().toggleEquity(),
  focus: () => toggleFocus(),
})
section.row.prepend(row.element)
section.set({ layout: '1', order: ['price'], sizes: [], active: 'price' })
const runInfo = document.createElement('div')
// La ayuda de la barra; la de cada panel, con el panel (PANELS).
setHelp('bar:runs', {
  title: 'Run',
  text:
    'Los runs guardados en runs/, del más nuevo al más viejo: cada uno, una estrategia con sus ' +
    'parámetros sobre unos datos.',
  blocks: [
    {
      title: 'Qué ves',
      rows: [
        ['id · +5.90%', 'el run y su rentabilidad total'],
        [
          'elegir uno',
          'lo abre y lo pone en la URL; cada gráfico, en su marco (o en el primero mayor que quepa)',
        ],
      ],
    },
  ],
})
setHelp('bar:reset', {
  title: `Reset (${k('view.reset')})`,
  text: 'Enseña el run entero en todos los gráficos, con la escala automática (AUTO).',
  blocks: [
    {
      title: 'Doble clic',
      text: 'en un gráfico, lo reinicia; en su eje de precios, solo enciende AUTO.',
    },
  ],
})

runInfo.className = 'host runinfo'
runInfo.dataset.helpSide = '' // una lista: la ayuda de sus filas, al lado (help.ts)
const trials = createTrialsView({
  openRun: (id) => {
    attempt(openRun(id))
    workspace.show('price')
  },
  notify,
})

const trades = createTradesView({ jump: jumpToFills, locate: landingOf })
// El enlace de la línea de la liquidación de la ficha: Trades, en la vista de la liquidación.
runInfo.addEventListener('click', (e) => {
  if (!(e.target instanceof Element && e.target.closest('[data-open-trades]'))) return
  trades.showFirstView()
  workspace.show('trades')
})

/** Los paneles fijos, por su id: los de PANEL_IDS (saved.ts), ni uno más ni uno menos, porque
 *  la disposición guardada los nombra. */
const SPECS: Record<PanelId, Omit<PanelSpec, 'id'>> = {
  // Hd-26: el panel se llama Chart; su id, 'price', se queda, porque lo nombran
  // la disposición guardada y los espacios.
  price: {
    title: 'Chart',
    element: section.element,
    actions: section.actions,
    help: {
      title: 'Chart',
      text: 'Las velas del run en su marco, cada una en su apertura.',
      blocks: [
        {
          title: 'Qué ves',
          rows: [
            ['▲ ▼', 'compras (blancos) y ventas (amarillos)', 'fills'],
            ['┈┈┈', 'niveles del grid'],
            ['┆ gris', 'faltan velas (la leyenda dice cuántas)', 'hueco'],
            ['fondo oscuro', 'minutos rehechos con trades', 'no es un hueco'],
          ],
        },
        {
          // En el título, para que la ficha no crezca: ya es una excepción del tope de líneas.
          title: `La leyenda (⌃ la recoge: ${k('view.legend')})`,
          rows: [
            ['👁 ⚙ ✕', 'ocultar, ajustes (con OK) y quitar'],
            [k('chart.indicators'), 'o ƒx Indicators: devuelve uno quitado'],
          ],
        },
        {
          title: 'Moverse',
          rows: [
            ['Ctrl+arrastrar', 'ver solo ese tramo; doble clic, todo'],
            [`⤢, ${k('panel.maximize')}`, 'maximiza o restaura el panel'],
          ],
        },
      ],
      warn:
        'Lo rehecho cuadra con la vela oficial de 5m; minuto a minuto, no se puede comprobar. ' +
        'Con "candles per pixel", el dibujo funde velas y la leyenda da una sola: amplía.',
      glossary: 'Fills dentro de la vela',
    },
  },
  equity: {
    title: 'Equity',
    element: host(equity.element, equityLegend, scaleButtons(equity)),
    help: {
      title: 'Equity',
      text: 'La cuenta, valorada a mercado al cierre de cada vela.',
      blocks: [
        {
          title: 'Qué ves',
          rows: [
            ['╌╌╌ gris', 'comprar y aguantar a 1x', 'hold'],
            [
              '— rojo',
              'al peor precio de la vela; en runs antiguos, al cierre (at close)',
              'liq. distance',
            ],
            // Las dos en una fila: la de arrastrarla bajo el gráfico (Hd-29) cabe en el techo.
            ['┆ gris, fondo', 'hueco; minutos rehechos'],
          ],
        },
        {
          title: 'Moverse',
          rows: [
            // Hd-29: de fábrica va detrás del gráfico principal, en su mismo marco y tramo.
            ['su pestaña', 'arrástrala bajo el gráfico: a la vez'],
            ['Ctrl+arrastrar', 'ver solo ese tramo; el precio lo sigue'],
            [`⤢, ${k('panel.maximize')}`, 'maximiza o restaura el panel'],
          ],
        },
      ],
      warn:
        'Con "candles per pixel", el dibujo funde velas (la roja no) y la leyenda da una sola: ' +
        'amplía.',
    },
    // Hd-29: una pestaña más del grupo del gráfico principal, detrás de él. Con
    // Trades abierto, en su grupo (en uno guardado con Equity · Trades debajo, es su sitio); sin
    // él, en el del principal; sin ninguno, debajo.
    place: [
      { direction: 'within', of: 'trades' },
      { direction: 'within', of: 'price' },
      { direction: 'below', size: 260, of: 'first' },
    ],
  },
  run: {
    title: 'Run',
    element: runInfo,
    help: {
      title: 'Run',
      text: 'La ficha del run elegido en la barra.',
      blocks: [
        {
          title: 'Qué ves',
          rows: [
            ['arriba', 'estrategia, datos y avisos'],
            ['Period…', 'las métricas, por grupos'],
            ['Parameters, Account', 'con qué se lanzó'],
            ['Provenance', 'con qué código'],
            ['ratón encima', 'cada métrica se explica al lado'],
          ],
        },
      ],
    },
    // Con Trials abierto, en su grupo, delante y primero, como de fábrica (Alt+3, carril-perfil,
    // ronda 7); sin él, en su columna de la derecha.
    place: [
      { direction: 'within', of: 'trials', index: 0 },
      { direction: 'right', size: 320, of: 'all' },
    ],
  },
  trials: {
    title: TABS_BEHIND.trials.title,
    element: trials.element,
    help: {
      title: 'Trials',
      text: 'El registro de pruebas: qué familia se puede congelar y, si no, por qué.',
      blocks: [
        {
          title: 'Qué ves',
          rows: [
            ['izquierda o arriba', 'familias y congeladas'],
            ['derecha o abajo', 'la elegida y sus pruebas'],
            ['clic en una prueba', 'su curva y sus comprobaciones; para incubar pide DSR ≥ 0.95'],
            ['Copy freeze command', 'copiar el comando; aquí solo se lee'],
            ['↻', 'vuelve a leer el registro'],
          ],
        },
      ],
    },
    place: { direction: 'within', of: TABS_BEHIND.trials.of },
  },
  trades: {
    title: TABS_BEHIND.trades.title,
    element: trades.element,
    help: {
      title: 'Trades',
      text:
        'Las operaciones del run, todas: en un grid, Round trips y Unpaired lots; en los demás, ' +
        'Position history.',
      blocks: [
        {
          title: 'Moverse',
          rows: [
            ['clic en una fila', 'el precio salta a sus velas'],
            [k('panel.trades'), 'lo abre o lo cierra'],
          ],
        },
      ],
      warn:
        'Los totales los da el servidor, nunca la suma de las filas: si no cuadran, o no se ' +
        'pudieron comprobar, los que no se pueden dar dicen "not available".',
    },
    place: [
      { direction: 'within', of: TABS_BEHIND.trades.of },
      { direction: 'within', of: 'price' },
      { direction: 'below', size: 260, of: 'first' },
    ],
  },
}
/** El orden de los paneles fijos en la lista del + de cada grupo (Hd-29a), que es también en el que
 *  se abren de fábrica: Trades, detrás de Equity, y Trials, detrás de Run. */
const ORDER: readonly PanelId[] = ['price', 'equity', 'trades', 'run', 'trials']
/** Los de PANEL_IDS, todos, en ese orden. */
const PANELS: (PanelSpec & { id: PanelId })[] = PANEL_IDS.toSorted(
  (a, b) => ORDER.indexOf(a) - ORDER.indexOf(b),
).map((id) => ({ id, ...SPECS[id] }))
const workspace = createWorkspace($('.dock'), $('.top'), PANELS, {
  onOpen: reopened,
  // La sección Chart, con sus gráficos y sus paneles de indicadores (Hd-20).
  minimumOf: (id) => (id === 'price' ? TAB_BAR + section.minimumHeight() : undefined),
  multiChart: toggleMultiChart,
  // El ⧉ de la sección copia su gráfico activo.
  copy: (id) => copyPanel(id === 'price' ? section.active() : id),
  fullscreen,
})
refitWorkspace = () => {
  section.refit()
  workspace.refit()
}
workspace.onChange(() => {
  showSyncButtons()
  scheduleSave()
  closePopoverIfHidden()
  drawBar.refit()
})
// Oculto tras otra pestaña, un gráfico no sigue a los demás (sin tamaño, no se le puede poner la
// vista): al volver a verse, como al reabrirlo.
workspace.onShown((id) => {
  reopened(id)
  if (id === 'price') for (const p of panels) if (p !== main) sync.settle(p.group)
})
showSyncButtons()
const options = createOptionsMenu()
// Solo lo de la aplicación: los indicadores, en la leyenda de cada gráfico.
options.addToggle(HELP_ON_HOVER)
options.addAction({
  label: 'Reset layout',
  help: {
    title: 'Reset layout',
    text: 'Vuelve a la disposición y los tamaños de fábrica; el run se queda.',
    blocks: [
      {
        title: 'Qué vuelve',
        rows: [
          ['paneles', 'los fijos, Run plegada; sin añadidos'],
          ['✛ 🔗 LOG AUTO', 'encendidos'],
          ['principal', 'en el marco del run, con su leyenda en automático'],
          ['franjas', 'las del volumen y del %B, a 90 px'],
        ],
      },
    ],
  },
  run: resetLayout,
})
const workspaceBlock = addWorkspaceBlock(options, {
  view: viewState,
  run: () => run?.id ?? null,
  runs: () => [...runSelect.options].map((o) => o.value),
  stopSaving: () => {
    saveNow()
    ready = false
  },
  saved: ({ charts }) => {
    for (const p of panels) if (charts[p.id]) p.saved(charts[p.id])
  },
  spaceChanged: (space) => attempt(drawings.setSpace(space)),
  drawingsSettled: () => drawings.settled(),
  notify: (text) => notify(text),
})
attempt(workspaceBlock.space().then((space) => drawings.setSpace(space)))
$('.hint').textContent = keyText(
  'Wheel: zoom · Shift+wheel or drag: pan · double-click: reset · ' +
    `? button or ${k('app.shortcuts')}: all controls`,
)

equity.onValues((v, time) => {
  const shown = main.shown()
  equityLegend.innerHTML = v
    ? curveValues(shown?.curve ?? [], v) +
      reconstructedLegend(shown, time) +
      gapLegend(shown, time) +
      densityLegend(equity.barsPerPixel())
    : ''
})
const controls = bindControls({
  charts: () => [main.chart, equity, ...panels.slice(1).map((p) => p.chart)],
  // La equity, si se mandó en ella o si es lo que se ve: con la sección tapada (Equity delante en
  // su grupo), los Alt+ no van a un gráfico fuera de la página, como antes de MC-0.
  activeChart: () =>
    (equityCommanded || !activePrice().chart.element.isConnected) && equity.element.isConnected
      ? equity
      : activePrice().chart,
  activate: (chart) => {
    // Un clic en el activo tras mandar en la equity le devuelve los Alt+, aunque la sección no
    // cambie de activo (y no avise).
    equityCommanded = chart === equity
    if (chart !== equity) section.activate(panelOf(chart).id)
  },
  panels: PANELS,
  workspace,
  list: $('.shortcuts'),
  candleCount: (chart) => panelOf(chart).shown()?.candles.length ?? 0,
  moved: sync.moved,
  copyCandle,
  copyView,
  copyPanel: () => copyPanel(activeCopyTarget()),
  stepTimeframe,
  openChart,
  layoutCharts,
  toggleFocus,
  toggleFullscreen: fullscreen,
  // La del activo; sin la sección a la vista, nada.
  toggleLegend: () => {
    if (activePrice().element.checkVisibility()) activePrice().toggleLegend()
  },
  closeChart,
  toggleOptions: options.toggle,
  // La del activo, colgada del botón de la fila; sin la sección a la vista, nada: la lista
  // colgaría de un control fuera de la página.
  toggleIndicators: () => {
    const button = row.element.querySelector<HTMLElement>('button.indicators')
    if (button?.checkVisibility()) activePrice().toggleAddList(button)
  },
  joinProfiles,
  drawUtility,
  drawTool: (kind, sticky) => drawTool(kind, sticky),
  selection: {
    selected: () => drawings.picking(),
    moves: () => drawings.movable(),
    copy: () => drawings.copySelected(),
    cut: () => drawings.cutSelected(),
    paste: (text) => drawings.paste(text),
    remove: () => drawings.deleteSelected(),
    duplicate: () => drawings.duplicateSelected(),
    single: () => selectedDrawing() !== null,
    settings: () => selectedBar.settings(),
    move: (bars, steps, big, repeat) => drawings.nudge(bars, steps, big, repeat),
  },
  undoDrawing: () => drawings.undo(),
  redoDrawing: () => drawings.redo(),
  escapeDrawing: () => drawings.escape(),
})
site.tools.append(controlsButton(controls.toggleList), options.element)

/** Crea un gráfico de precio y lo sincroniza; `tf`, su marco (null: el que le dé el run). */
function addPricePanel(id: string, tf: Timeframe | null, glued: TimeChart[] = []) {
  const panel: PricePanel = createPricePanel({
    id,
    glued,
    tf,
    onPickTf: (tf) => attempt(changeChartTf(panel, tf)),
    onToggle: (name) => {
      if (name === 'link' && panel.group.link()) sync.settle(panel.group)
      // La franja de la equity cambia su mínimo, como poner un indicador (Hd-20).
      if (name === 'equity') refitWorkspace()
      showRow()
      scheduleSave()
    },
    onClose: () => closeOne(id),
    tpoData,
    volumeProfileData,
    drawing: () => drawings.drawing(),
    drewOnPress: () => drawings.drewOnPress(),
    joins: (period) =>
      run ? joinsInRun(joinsOf(run.instrument, period), period, run.start, run.end) : [],
  })
  panel.chart.onScaleChange(() => {
    showRow()
    scheduleSave()
  })
  // Poner o quitar un panel de indicador, o cambiar su alto, cambia el mínimo de su Chart (Hd-20).
  // El alto que se le dio se apunta al soltar su separador (onPaneResize), después de que los
  // paneles cambiaran (onPaneLayout): sin el segundo aviso, el mínimo se quedaría en el de antes.
  panel.chart.onPaneLayout(() => refitWorkspace())
  panel.chart.onPaneResize(() => refitWorkspace())
  panel.mark(marked)
  panels.push(panel)
  sync.add(panel.group)
  drawings.addSurface(id, panel.chart.drawings())
  return panel
}

/** Quita un gráfico añadido, al cerrar su panel. */
function removePricePanel(panel: PricePanel) {
  sync.remove(panel.group)
  panels.splice(panels.indexOf(panel), 1)
  warnings.delete(panel.id)
  fallbacks.delete(panel.id)
  levelsOf.delete(panel.id)
  drawings.removeSurface(panel.id)
  panel.dispose()
  showStatus()
  showUrl()
}

/** El gráfico de precio de `chart`: él mismo, o el principal para la equity. */
const panelOf = (chart: TimeChart) => panels.find((p) => p.chart === chart) ?? main

/** El gráfico de precio `id`; el principal si no hay ninguno así. */
function panelById(id: string): PricePanel {
  return panels.find((p) => p.id === id) ?? main
}

/** El gráfico de precio activo de la sección: el de la fila y los Alt+. */
function activePrice(): PricePanel {
  return panelById(section.active())
}

/** Enseña en la fila de la sección el estado del activo y, en la primera línea de la leyenda de
 *  cada gráfico, con dos o más, cuál es ("Chart 3 · 15m") y, tenue, en qué difiere de lo de fábrica
 *  (MC-3 = a: la fila solo enseña el activo). */
function showRow() {
  const active = activePrice()
  const order = section.order()
  const state = active.state()
  row.show({
    tf: active.shown()?.tf ?? active.tf(),
    log: state.log,
    auto: state.auto,
    cross: state.cross,
    link: state.link,
    equity: state.equity === true,
    focused: section.focused(),
    slot: order.indexOf(active.id) + 1,
    count: order.length,
  })
  for (const p of panels) {
    const slot = order.indexOf(p.id) + 1
    const tf = p.shown()?.tf ?? p.tf()
    if (order.length < 2 || slot === 0) {
      p.setTitle({ chart: null, tf, notes: [] })
      continue
    }
    const s = p.state()
    const notes = [
      !s.log && 'linear',
      !s.auto && 'manual scale',
      !s.link && 'unlinked',
      !s.cross && 'no crosshair sync',
    ].filter((n) => n !== false)
    p.setTitle({ chart: slot, tf, notes })
  }
}

/** Pone los gráficos en la sección como dice `state` y enseña su fila y sus leyendas. */
function place(state: SectionState) {
  section.set(state)
  showRow()
  showSyncButtons()
}

/** Agranda el activo dentro de la sección, o vuelve a la rejilla (Focus, Alt+Shift+0; MC-2 = a). */
function toggleFocus() {
  if (!workspace.isOpen('price')) return
  section.toggleFocus()
  showRow()
  workspace.refit()
}

/** La pantalla completa del navegador (⛶, `Space w F`): solo con un panel maximizado. */
function fullscreen() {
  if (!workspace.maximized())
    return notify(keyText(`Maximize a panel first (${k('panel.maximize')})`))
  toggleFullscreen().catch((error: unknown) =>
    notify(`Full screen failed: ${error instanceof Error ? error.message : error}`),
  )
}

/** Lo que copia Alt+Shift+C: el panel activo de dockview y, si es la sección Chart, su gráfico
 *  activo. */
function activeCopyTarget(): string | null {
  const id = workspace.activePanel()
  return id === 'price' ? section.active() : id
}

/** Un gráfico cerrado no sigue al otro: al reabrirlo, se le pone la vista del que quedó abierto, y
 *  los dos se ajustan a los demás gráficos. */
function reopened(id: string) {
  if (id === 'trials') return void trials.refresh()
  if (id === 'run' || id === 'trades') return
  const [opened, other] = id === 'price' ? [main.chart, equity] : [equity, main.chart]
  if (pendingJump) {
    const jump = pendingJump
    pendingJump = null
    // Ya pintado con su tamaño, como el tramo de un enlace (showLinkView).
    requestAnimationFrame(() => requestAnimationFrame(() => sync.spanned(opened, jump)))
    return
  }
  const range = other.range()
  if (range) opened.setRange(range)
  sync.settle(main.group)
}

/** ✛ y 🔗 salen solo con dos o más gráficos de precio a la vista: con uno no hay
 *  con quién sincronizar, y sus botones no harían nada. Con la sección a la vista cuentan todos sus
 *  gráficos; sin ella, la equity cuenta como el principal, al que va pegada. Su estado se
 *  conserva. */
function showSyncButtons() {
  const visible = workspace.isOpen('price') ? panels.length : workspace.isOpen('equity') ? 1 : 0
  root.classList.toggle('single-chart', visible < 2)
}

/** Crea el gráfico añadido `id` en el marco `tf`, desde `source` (el activo): si hay run, lo carga
 *  con la vista de `source` y, ya colocado, su misma ventana de tiempo (loadNew). Colocarlo en la
 *  sección es cosa de quien llama. */
function addChart(id: string, tf: Timeframe, source: PricePanel): PricePanel {
  const view = source.chart.visibleTimes()
  const panel = addPricePanel(id, tf)
  controls.bindChart(panel.chart)
  if (run) attempt(loadNew(panel, tf, view, source))
  return panel
}

/** Abre otro gráfico de precio junto al activo, en su mismo marco,
 *  y lo hace activo: la sección pasa a la disposición de
 *  su familia con uno más (familyStep). Alt+N. */
function openChart() {
  if (panels.length >= MAX_CHARTS) return notify(`At most ${MAX_CHARTS} charts`)
  const source = activePrice()
  const tf = source.tf()
  const layout = familyStep(section.layout(), 1)
  if (!tf || !layout) return
  // La sección pasa a ser el panel activo (el de Alt+0 y Alt+Shift+C), como un clic en ella.
  workspace.show('price')
  const id = newChartId()
  addChart(id, tf, source)
  const order = [...section.order()]
  order.splice(order.indexOf(source.id) + 1, 0, id)
  place(evenSection(layout, order, id))
}

/** Cierra el gráfico activo (Alt+W): la sección pasa a su familia con uno menos y el activo, al
 *  de antes (closeOne). Con uno solo, cierra la sección Chart, como antes de MC-0. El principal también se
 *  cierra con otros abiertos, y el siguiente pasa a serlo (MC-5 = b, closeCharts). Con la equity
 *  mandada o tapando la sección, la cierra a ella. */
function closeChart(chart: TimeChart) {
  if (chart === equity) return workspace.close('equity')
  if (section.order().length <= 1) return workspace.close('price')
  closeOne(section.active())
}

/** Cierra el gráfico `id`, con otros en la sección (su ✕, o Alt+W con el activo). Si era el activo, lo
 *  pasa a ser el de antes; si no, el activo sigue siéndolo, aunque herede el puesto del principal. */
function closeOne(id: string) {
  const order = section.order()
  const layout = familyStep(section.layout(), -1)
  if (order.length < 2 || !layout) return
  const active = section.active()
  const next = id === active ? order[order.indexOf(id) - 1] : active
  const focused = document.activeElement?.closest('.chart-close') != null
  const left = closeCharts([id])
  place(evenSection(layout, left, next !== undefined && left.includes(next) ? next : 'price'))
  markClosed()
  // El foco del teclado estaba en una ✕, que ya no está: a la del activo o, solo, a la fila.
  if (focused) focusAfterClose()
}

/** Pone el foco en la ✕ del gráfico activo o, si es el único y no la lleva, en su marco, en la fila. */
function focusAfterClose() {
  const close = panelById(section.active()).element.querySelector<HTMLElement>('.chart-close')
  const tf = [...row.element.querySelectorAll<HTMLElement>('.tf-choices .on, .tf-folded')]
  const target = close?.hidden === false ? close : tf.find((b) => b.checkVisibility())
  target?.focus({ preventScroll: true })
}

/** Quita de la sección los gráficos `closing` y devuelve el orden de los que quedan; colocarlos es
 *  cosa de quien llama. Si entre ellos va el principal y queda alguno, el primero que queda pasa a
 *  ser el principal con todo lo suyo. El principal es siempre 'price': el que
 *  lleva pegadas Equity y Trades y al que atan el run Reset layout (Hd-19c), Alt+V, los saltos de
 *  Trades, lo guardado y `charts=`. Así que no cambia de id: toma lo del heredero (inherit), que se
 *  quita, y queda en su puesto. Se ve lo mismo que si el heredero hubiera pasado al puesto 1, y lo
 *  guardado y los enlaces no cambian de forma. */
function closeCharts(closing: readonly string[]): string[] {
  const left = section.order().filter((id) => !closing.includes(id))
  for (const id of closing) if (id !== 'price') removePricePanel(panelById(id))
  if (!closing.includes('price') || left.length === 0) return left
  const [heir] = left
  inherit(panelById(heir))
  return left.map((id) => (id === heir ? 'price' : id))
}

/** El principal pasa a enseñar lo que enseñaba `heir`, que se quita: su marco, sus interruptores
 *  (🔗, ✛, LOG y, tras cargar, AUTO), lo elegido para su leyenda, su franja Equity, sus altos y su
 *  vista. La equity, pegada al principal, se recarga con él en ese marco. */
function inherit(heir: PricePanel) {
  const tf = heir.tf()
  const view = heir.chart.visibleTimes()
  main.restore(heir.state())
  removePricePanel(heir)
  if (!tf) return
  setTf(main, tf)
  if (!run) return showUrl()
  const load = main.startLoad()
  attempt(
    busy(loadFitting(main, tf, view, load)).then(() => {
      sync.settle(main.group)
      showUrl()
    }),
  )
}

/** El id de un gráfico nuevo: price-2, price-3… el primero libre. */
function newChartId(): string {
  let n = 2
  while (panels.some((p) => p.id === `price-${n}`)) n++
  return `price-${n}`
}

/** Abre o cierra el menú Multi Chart (Alt+G), colgado del botón de la sección, si se ve (Chart
 *  delante en su grupo), o, maximizada, sin él, de los de su fila. */
function layoutCharts() {
  const button = section.element.closest('.dv-groupview')?.querySelector<HTMLElement>('.multichart')
  if (button?.checkVisibility()) toggleMultiChart(button)
  else if (button && section.actions.checkVisibility()) toggleMultiChart(button, section.actions)
}

/** El menú Multi Chart del botón de la sección, `anchor`: una fila por
 *  número de gráficos, de 1 a MAX_CHARTS, con sus disposiciones, cada una con su dibujo; resaltada,
 *  la de ahora. Elegir una la pone desde el activo (arrangeCharts). Flechas, Intro y Esc, como en
 *  los demás menús (menuKeys). Con el botón oculto, debajo de `at`, y Esc devuelve el foco a donde
 *  estaba. */
function toggleMultiChart(anchor: HTMLElement, at?: HTMLElement) {
  const wasOpen = anchor.getAttribute('aria-expanded') === 'true'
  const current = section.layout()
  const title = document.createElement('div')
  title.className = 'popup-title'
  title.textContent = 'Multi Chart'
  const list = document.createElement('div')
  list.className = 'layout-rows'
  const rows: HTMLElement[][] = []
  for (let count = 1; count <= MAX_CHARTS; count++) {
    const row = document.createElement('div')
    row.className = 'layout-row'
    const label = document.createElement('span')
    label.className = 'layout-count'
    label.textContent = String(count)
    const buttons = LAYOUTS.filter((l) => l.count === count).map((layout) => {
      const b = document.createElement('button')
      b.type = 'button'
      b.className = 'layout-choice'
      b.title = layout.label
      b.setAttribute('aria-label', layout.label)
      b.setAttribute('aria-pressed', String(layout === current))
      b.dataset.layout = layout.id
      b.style.setProperty('--icon', layoutIcon(layout.shape, layout.first))
      b.addEventListener('click', () => {
        closePopover()
        arrangeCharts(layout)
      })
      return b
    })
    row.append(label, ...buttons)
    list.append(row)
    rows.push(buttons)
  }
  togglePopover({
    anchor,
    at,
    otherwise: at && (document.activeElement as HTMLElement),
    label: 'Multi Chart',
    content: [title, list],
    className: 'multichart',
  })
  if (!wasOpen)
    menuKeys(
      list,
      rows,
      rows.flat().find((b) => b.getAttribute('aria-pressed') === 'true'),
    )
}

/** Pone los gráficos en la disposición `layout` (Hd-28) dentro de la sección, desde el activo.
 *  Se conservan los que hay, en su orden (el principal, el primero), cada uno con su marco, sus
 *  indicadores y su vista. Si faltan, los nuevos nacen en el marco del activo (Hd-19b) y con los
 *  indicadores de fábrica; si sobran, se cierran los últimos, nunca el activo, y lo dice la barra.
 *  Con "1" queda el activo: si no es el principal, se cierra el principal y el activo pasa a serlo
 *  (MC-5 = b, closeCharts). Las partes, iguales. */
function arrangeCharts(layout: ChartLayout) {
  workspace.show('price')
  const from = activePrice()
  const tf = from.tf()
  let active = from.id
  let order = [...section.order()]
  const extra = order.length - layout.count
  if (extra > 0) {
    const closing = order
      .filter((id) => id !== from.id)
      .reverse()
      .slice(0, extra)
    order = closeCharts(closing)
    // El activo, si heredó el puesto del principal, es ahora él.
    if (!order.includes(active)) active = 'price'
    if (closing.length > 0) notify(`Closed ${closing.length} chart${closing.length > 1 ? 's' : ''}`)
  }
  while (tf && order.length < layout.count) {
    const id = newChartId()
    addChart(id, tf, from)
    order.push(id)
  }
  place(evenSection(layout, order, active))
}

/** Pasa el gráfico de `chart` (el principal, para la equity) al marco anterior (-1) o al
 *  siguiente (+1) del que enseña (si el suyo no cabe en el run, el que enseña es otro). */
function stepTimeframe(chart: TimeChart, step: number) {
  const panel = panelOf(chart)
  const from = panel.shown()?.tf ?? panel.tf()
  const tf = from && TIMEFRAMES[TIMEFRAMES.indexOf(from) + step]
  if (tf) attempt(changeChartTf(panel, tf))
}

/** Copia en texto la vela bajo la cruz de `chart`, con la curva y los fills de esa vela, y lo
 *  dice. */
function copyCandle(chart: TimeChart) {
  const panel = panelOf(chart)
  const shown = panel.shown()
  const time = panel.cursorTime()
  const i = time === null ? undefined : shown?.position.get(time)
  if (!shown || time === null || i === undefined) return notify('No candle under the cursor')
  navigator.clipboard.writeText(candleText(shown, i)).then(
    () => notify(`Copied ${formatSeconds(time)}`),
    (error: unknown) => notify(`Copy failed: ${error instanceof Error ? error.message : error}`),
  )
}

/** Copia el enlace de lo que enseña el gráfico principal: el run, su marco y el tramo a la vista
 *  (`&tf=…&view=`), y lo dice. Sin `charts=`: quien lo abre conserva sus
 *  gráficos y su disposición guardada, con el principal en este marco. */
function copyView() {
  const axis = main.group.axis()
  const range = main.chart.range()
  const span = axis && range ? visibleSpan(axis, range) : null
  const tf = main.shown()?.tf
  if (!span || !run || !tf) return notify('No view to copy')
  const query = `run=${encodeURIComponent(run.id)}&tf=${tf}&view=${formatView(span)}`
  const link = `${location.origin}${location.pathname}?${query}`
  navigator.clipboard.writeText(link).then(
    () => notify('Link copied'),
    (error: unknown) => notify(`Copy failed: ${error instanceof Error ? error.message : error}`),
  )
}

/** Lo que copia el panel `id` (Hd-24, copytext.ts), con el espacio de trabajo cargado (M9 de
 *  revisor-27: con su nombre, un agente lo lee en /api/shelves/workspaces/{name}). Si aún no tiene
 *  qué (sin run, o cargando), por qué. */
function panelText(id: string | null): Copied | { error: string } {
  const copied = ownText(id)
  if ('error' in copied) return copied
  // Un Chart dice también sus dibujos (Dib3): cuántos, la herramienta, el imán, la regla y la
  // tabla de todos los del instrumento en el espacio (barra-diseno.md §3).
  const panel = panels.find((p) => p.id === id)
  const drawn = panel
    ? withPositions(
        withDrawings(copied, drawingsCopy(panel)),
        boxes.rows().map((r) => ({
          id: r.drawing.id,
          tool: r.drawing.tool,
          numbers:
            r.numbers instanceof Error
              ? { error: r.numbers.message }
              : ((r.numbers as unknown as Record<string, unknown>) ?? null),
          notes: boxNotes(r.drawing),
        })),
        '/api/position',
      )
    : copied
  const seen = [
    ['Fullscreen', inFullscreen()],
    ['Maximized', workspace.maximized()],
  ] as const
  // Cada línea va tras la primera, así que se ponen al revés.
  const context = seen.reduce((c, [key, on]) => withContextLine(c, key, on ? 'on' : 'off'), drawn)
  return withContextLine(context, 'Workspace', workspaceBlock.loadedText())
}

/** Lo que el ⧉ del gráfico `panel` dice de los dibujos. */
function drawingsCopy(panel: PricePanel): DrawingsCopy {
  const s = drawings.summary()
  return {
    count: s.count,
    hidden: s.hidden,
    hiddenAll: s.hiddenAll,
    locked: s.locked,
    tool: s.tool,
    magnet: s.magnet,
    stay: stayPref.get(),
    ruler: s.ruler,
    skipped: s.skipped,
    refused: s.refused,
    api: s.instrument ? `/api/drawings/${s.space}/${s.instrument}` : null,
    drawings: [...drawings.drawings()],
    view: panel.chart.visibleTimes(),
    prices: panel.chart.visiblePrices(),
  }
}

/** Lo que copia el panel `id`: un Chart, sus velas a la vista; Equity, su curva a la vista;
 *  Trades, su tabla entera con su filtro y su orden; Run, la ficha; Trials, el registro. */
function ownText(id: string | null): Copied | { error: string } {
  const notYet = (what: string) => ({ error: `Nothing to copy yet: ${what}` })
  if (id === 'equity') {
    const view = main.shown()
    if (!view) return notYet('no run loaded')
    return equityText(view, equity.visibleTimes(), {
      log: equity.logScale(),
      auto: equity.autoScaled(),
    })
  }
  if (id === 'trades') {
    const state = trades.snapshot()
    return state ? tradesText(state) : notYet('Trades is loading')
  }
  if (id === 'run')
    return runCard
      ? runText(runCard.id, runCard.detail, runCard.events, runHelp())
      : notYet('no run loaded')
  if (id === 'trials') {
    const state = trials.snapshot()
    return state ? trialsText(state) : notYet('the registry is loading')
  }
  const panel = panels.find((p) => p.id === id)
  if (!panel) return { error: 'No panel to copy' }
  const view = panel.shown()
  // Al cambiar de run, la vista de antes hasta que llega la nueva, entera: nada del run nuevo.
  if (!view) return notYet('the chart is loading')
  const state = panel.state()
  return chartText(view, {
    name: chartName(panel.id),
    id: panel.id,
    wanted: panel.tf(),
    visible: panel.chart.visibleTimes(),
    layout: section.layout().id,
    section: sectionLines(),
    equity: state.equity === true,
    log: state.log,
    auto: state.auto,
    legend: panel.legend(),
    levels: levelsOf.get(panel.id) ?? [],
    reasonLabel: runHelp().reasonLabel,
    warnings: warnings.get(panel.id) ?? [],
  })
}

/** Lo que dice de la sección el texto de un gráfico (Hd-24, MC-0): cuántos hay, el activo, cada
 *  uno en una línea ("1 price 4h log auto linked cross", lo mismo que su leyenda) y si está en
 *  Focus. */
function sectionLines() {
  const order = section.order()
  const active = section.active()
  return {
    count: order.length,
    slot: order.indexOf(active) + 1,
    active,
    charts: order.map((id, i) => {
      const p = panelById(id)
      const st = p.state()
      return [
        i + 1,
        id,
        p.shown()?.tf ?? p.tf() ?? '',
        st.log ? 'log' : 'linear',
        st.auto ? 'auto' : 'manual',
        st.link ? 'linked' : 'unlinked',
        st.cross ? 'cross' : 'no-cross',
        ...(st.equity ? ['equity'] : []),
      ].join(' ')
    }),
    focus: section.focused(),
  }
}

/** Copia en texto el panel `id` (su ⧉, o Alt+Shift+C con el activo) y lo dice en la barra: "Copied
 *  N rows" o por qué no. */
function copyPanel(id: string | null) {
  const copied = panelText(id)
  if ('error' in copied) return notify(copied.error)
  navigator.clipboard.writeText(copied.text).then(
    () => notify(copiedNotice(copied)),
    (error: unknown) => notify(`Copy failed: ${error instanceof Error ? error.message : error}`),
  )
}

/** Pone en el grupo del principal el tramo del `view=` de un enlace, como tras Ctrl+arrastrar
 *  (los 🔗 lo siguen, con AUTO), con el vacío que traiga más allá del run (D3-b). Uno que no se
 *  entiende o que cae entero fuera del run se ignora con un aviso en la barra. */
function showLinkView(text: string) {
  const span = parseView(text)
  if (!span) return notify(`Unreadable view in the link, ignored: ${text}`)
  const axis = main.group.axis()
  const range = axis && clipToRun(axis, span) ? spanRange(axis, span) : null
  if (!range) return notify('The view in the link is outside the run, ignored')
  // A dos fotogramas: tras la vista de la carga, sync.settle y autoAfterDraw, que lo pisarían.
  requestAnimationFrame(() => requestAnimationFrame(() => sync.spanned(main.chart, range)))
}

/** Un aviso breve en la barra, que se va solo (los de la carga van en status, y se quedan). */
let noticeTimer = 0
function notify(text: string) {
  // En un nodo nuevo cada vez: así un lector de pantalla dice también el segundo de dos iguales.
  const said = document.createElement('span')
  said.textContent = text
  notice.replaceChildren(said)
  clearTimeout(noticeTimer)
  noticeTimer = window.setTimeout(() => (notice.textContent = ''), 2500)
}

$('.reset').addEventListener('click', controls.resetView)
runSelect.addEventListener('change', () => {
  // Con el foco en el selector, las flechas cambiarían de run en vez de mover el gráfico.
  runSelect.blur()
  attempt(openRun(runSelect.value))
})

/** Abre lo de la URL y, para lo que no diga, lo guardado (los gráficos, si la URL no los trae o
 *  trae los mismos: así recargar conserva la disposición y un enlace con otros manda). Un run
 *  guardado que ya no existe se cambia por el más nuevo. Un `tf=` sin `charts=` (el enlace de
 *  Alt+V, o uno de antes de Hd-19) es el marco del principal; con ellos, el de sus 'bar'. */
async function start() {
  const [runs, help] = await Promise.all([listRuns(), getHelp()])
  registerHelp(help)
  for (const run of runs) runSelect.append(new Option(runLabel(run), run.run_id))
  const params = new URLSearchParams(location.search)
  const linkTf = params.get('tf')
  const charts = chartsFromUrl(params.get('charts'), linkTf, MAX_CHARTS)
  const savedCharts = saved ? withOwnTfs(saved) : null
  const wanted =
    saved !== null && savedCharts !== null && (!charts || sameCharts(charts, savedCharts))
  // Si lo guardado no se puede reabrir, los gráficos de la URL, si los trae.
  const fromSaved = wanted && restore(saved, savedCharts)
  if (!fromSaved && charts) openCharts(charts)
  const mainTf = charts ? null : TIMEFRAMES.find((t) => t === linkTf)
  if (mainTf) setTf(main, mainTf)
  const savedRun = saved && runs.some((r) => r.run_id === saved.run) ? saved.run : null
  const id = params.get('run') ?? savedRun ?? runs[0]?.run_id
  if (!id) throw new Error('no runs in runs/: run a backtest first (README.md, "Probarlo")')
  await openRun(id)
  // Ya sin él en la barra de direcciones (showUrl): recargar vuelve a lo de siempre.
  const view = params.get('view')
  if (view !== null) showLinkView(view)
  ready = true
  scheduleSave()
}

/** Los marcos que enseñan los gráficos de `states` (`shown`, si no es el suyo) en el orden de sus
 *  ids, 'price', 'price-2', 'price-3'…: el de `?charts=`. */
function tfsInOrder(states: Record<string, OwnChartState>): Timeframe[] {
  const order = (id: string) => Number(id.split('-')[1] ?? 1)
  return Object.entries(states)
    .sort(([a], [b]) => order(a) - order(b))
    .map(([, state]) => state.shown ?? state.tf)
}

/** Si `charts` (de la URL) son los mismos gráficos, con los mismos marcos a la vista, que `states`:
 *  así, recargar con un marco que no cabía conserva la disposición y el marco elegido. */
function sameCharts(charts: Timeframe[], states: Record<string, OwnChartState>): boolean {
  return tfsInOrder(states).join() === charts.join()
}

/** Abre los gráficos de la URL con la disposición de fábrica: en columnas, cada uno a la derecha
 *  del anterior, dentro de la sección. */
function openCharts(charts: Timeframe[]) {
  const [first, ...rest] = charts
  setTf(main, first)
  const ids = rest.map((tf, i) => {
    const id = `price-${i + 2}`
    addChart(id, tf, main)
    return id
  })
  place(sectionOf(['price', ...ids]))
}

/** Reabre la disposición y los gráficos guardados (`charts`, los de `state` con su marco) y dice
 *  si pudo; si la disposición no se puede leer, se queda la de fábrica y lo guardado se olvida.
 *  Los paneles que no conocía salen como pestaña detrás de la suya (withNewPanels). */
function restore(state: Saved, charts: Record<string, OwnChartState>): boolean {
  if (!workspace.restore(withNewPanels(state))) {
    forgetSaved()
    return false
  }
  // Los títulos, los de hoy: lo guardado lleva los de entonces ("Price 1h" antes de Hd-26 y Hd-27).
  for (const p of PANELS) workspace.setTitle(p.id, p.title)
  if (charts.price) {
    setTf(main, charts.price.tf)
    main.restore(charts.price)
  }
  const placed = state.section ?? sectionOf(['price'])
  for (const id of placed.order.slice(1)) {
    const own = charts[id]
    const panel = addChart(id, own?.tf ?? charts.price?.tf ?? TIMEFRAMES[0], main)
    if (own) panel.restore(own)
  }
  place(placed)
  workspace.setUnfolded(state.runUnfolded === true)
  drawings.setLockAll(state.drawingsLocked === true)
  drawings.setHideAll(state.drawingsHidden === true)
  equity.setLogScale(state.equity.log)
  equitySavedAuto.set(state.equity.auto)
  return true
}

/** Vuelve a la disposición de fábrica: solo el gráfico principal, en el marco del run (o el
 *  primero mayor que quepa, como al abrirlo sin nada guardado; Hd-19c, Cayi, 2026-12-06), con ✛,
 *  🔗, LOG y AUTO encendidos, y la equity con LOG y AUTO. Se guarda como cualquier cambio: recargar
 *  después la reabre (el run sigue siendo el de ahora). Es "Reset layout" del menú ⚙. */
function resetLayout() {
  workspace.reset()
  for (const p of panels.filter((p) => p !== main)) removePricePanel(p)
  place(sectionOf(['price']))
  main.restore({ cross: true, link: true, log: true, auto: true })
  main.chart.setAutoScale(true)
  equity.setLogScale(true)
  equity.setAutoScale(true)
  if (run) {
    const { bar } = run
    attempt(busy(firstFitting(bar)).then((tf) => changeChartTf(main, tf)))
  }
  showUrl()
}

/** Si ya se puede guardar: hasta que start reabre lo guardado, guardar lo borraría. */
let ready = false
let saveTimer = 0
/** Guarda la vista en un momento (los cambios llegan a ráfagas: arrastrar un borde, la escala). */
function scheduleSave() {
  if (!ready) return
  clearTimeout(saveTimer)
  saveTimer = window.setTimeout(saveNow, 300)
}
function saveNow() {
  clearTimeout(saveTimer)
  const state = viewState()
  if (state) save(state)
}
/** Lo que se ve, como lo guarda saveNow (y un espacio de trabajo); null hasta que start reabre lo
 *  guardado. */
function viewState(): Saved | null {
  const charts = chartStates()
  if (!ready || !run || !charts?.price) return null
  return {
    run: run.id,
    tf: charts.price.tf,
    layout: workspace.toJSON(),
    charts,
    equity: { log: equity.logScale(), auto: equity.autoScaled() },
    known: [...PANEL_IDS],
    runUnfolded: workspace.unfolded(),
    section: section.state(),
    // Solo encendidos: lo guardado antes, sin ellos, es apagado (y así no lleva "•").
    drawingsLocked: drawings.lockedAll() || undefined,
    drawingsHidden: drawings.hiddenAll() || undefined,
  }
}

/** La sección con los gráficos `order` en columnas, a partes iguales y el principal activo. */
function sectionOf(order: string[]): SectionState {
  return evenSection(columnsOf(order.length), order, 'price')
}

/** La sección con los gráficos `order` en la disposición `layout`, a partes iguales (evenParts), y
 *  `active` de activo: lo que ponen Multi Chart, Alt+N y Alt+W. */
function evenSection(layout: ChartLayout, order: string[], active: string): SectionState {
  return { layout: layout.id, order, sizes: evenParts(layout), active }
}

/** El estado de cada gráfico, por su id, con su marco (el elegido) y, si enseña otro porque el
 *  suyo no cabe en el run, el que enseña (`shown`); null si alguno aún no tiene marco (el
 *  principal, antes del primer run). */
function chartStates(): Record<string, OwnChartState> | null {
  const states: Record<string, OwnChartState> = {}
  for (const p of panels) {
    const tf = p.tf()
    if (!tf) return null
    const shown = p.shown()?.tf
    states[p.id] = { ...p.state(), tf, ...(shown && shown !== tf ? { shown } : {}) }
  }
  return states
}
// Lo pendiente, también al cerrar o recargar la página.
window.addEventListener('pagehide', saveNow)
// Al ir a otra URL en la misma pestaña (Data, un enlace), Chromium guarda la página en su
// back-forward cache aunque el index.html llegue con no-store (api.py; la 158 lo hace): seguiría
// viva con todos sus gráficos, cientos de MB (revisor-26). Al irse (tras guardar, arriba) se
// sueltan, y al volver con Atrás se recarga: el panel se reabre con la URL y lo guardado.
window.addEventListener('pagehide', (event) => {
  if (!event.persisted) return
  for (const p of panels) p.dispose()
  equity.dispose()
  fetched.clear()
  fetchedTpo.clear()
  fetchedVolume.clear()
})
window.addEventListener('pageshow', (event) => {
  if (event.persisted) location.reload()
})
equity.onScaleChange(scheduleSave)

/** El run que se ve (el último que se pidió), las columnas de su curva que se pintan, su marco
 *  (`bar` de su config: el de un gráfico sin nada guardado y el del principal tras Reset layout), la
 *  barra en que ejecuta (`execution_bar` de su config, o su `bar` en las antiguas, que no la traen)
 *  y de dónde a dónde van sus datos (`start` y `end` de su config, en segundos UTC). */
let run: {
  id: string
  instrument: string
  curve: CurveColumn[]
  /** Las columnas de la curva para las líneas del run sobre el precio (runLineColumnsOf). */
  lineColumns: string[]
  bar: Timeframe
  executionBar: string
  start: number
  end: number
} | null = null
/** La ficha del run que se ve, con las marcas de su marco, para copiarla (panelText). */
let runCard: { id: string; detail: RunDetail; events: ChartEvent[] } | null = null
/** Los niveles del grid que pinta cada gráfico de precio, por su id, para copiarlos. */
const levelsOf = new Map<string, number[]>()
/** Lo que ha dado la API para el run que se ve, por marco: los gráficos del mismo marco lo
 *  comparten. Lo que no cupo (413) también se guarda, así que se pide una vez por run y marco: a
 *  la API le cuesta contar las velas de 1m de años; otro fallo, no. */
const fetched = new Map<Timeframe, Promise<ChartData>>()
/** El TPO que ha dado la API para el run que se ve, por periodo, fila, uniones y colas (tpoKey):
 *  los gráficos con el mismo lo comparten, y volver a uno de los últimos `PROFILES_KEPT` que se
 *  usaron no lo vuelve a pedir. */
const fetchedTpo = new Map<string, Promise<TpoData>>()
/** El perfil de volumen que ha dado la API para el run que se ve, por periodo, fila, POC
 *  prolongados y uniones (volumeKey), como el TPO. */
const fetchedVolume = new Map<string, Promise<VolumeProfileData>>()
/** Cuántas respuestas guarda cada una (unos MB cada una con muchos perfiles): sin tope, cada Alt++
 *  dejaba otra, ~2,7 MB con d4e2 por días (revisor-10). */
const PROFILES_KEPT = 8
let runLoad: AbortController | null = null

/** Lo de `fetched` para `key` o, si no está, lo que traiga `get`, guardado ahí con las últimas
 *  `PROFILES_KEPT` que se usaron. Si falla, lo dice en la barra ("`what`: el error") y no se
 *  guarda. */
function fetchedOr<T>(
  fetched: Map<string, Promise<T>>,
  key: string,
  what: string,
  get: () => Promise<T>,
): Promise<T> {
  return cachedIn(fetched, key, PROFILES_KEPT, () => {
    const data = get()
    data.catch((error: unknown) => {
      if (fetched.get(key) === data) fetched.delete(key)
      setStatus(`${what}: ${error instanceof Error ? error.message : String(error)}`, 'error')
    })
    return data
  })
}

/** El TPO del run que se ve, como lo pide `r`. */
function tpoData(r: TpoRequest): Promise<TpoData> {
  return fetchedOr(fetchedTpo, tpoKey(r), 'TPO', () =>
    getTpo(run!.id, r.period, r.row, r.joins, r.tailRows),
  )
}

/** El perfil de volumen del run que se ve, como lo pide `r`. */
function volumeProfileData(r: VolumeRequest): Promise<VolumeProfileData> {
  return fetchedOr(fetchedVolume, volumeKey(r), 'Volume profile', () =>
    getVolumeProfile(run!.id, r.period, r.row, r.pocs, r.joins),
  )
}

/** Junta el perfil bajo el cursor de `chart` con el siguiente (`step` 1) o deshace su última unión
 *  (-1), en el TPO y en el perfil de volumen que se ven (joins.ts). Con el mismo periodo, las
 *  uniones son las mismas y se cambian una vez; con periodos distintos, cada uno las suyas. */
function joinProfiles(chart: TimeChart, step: 1 | -1) {
  const panel = panelOf(chart)
  const shown = panel.shown()
  const time = panel.cursorTime()
  if (!run || !shown || time === null) return notify('No profile under the cursor')
  const seen = [
    studySeen(shown, 'tpo') && shown.tpo,
    studySeen(shown, 'vprofile') && shown.vprofile,
  ].filter((p) => p !== false && p !== null)
  const changes = joinsStep(seen, (period) => joinsOf(run!.instrument, period), time, step)
  for (const [period, joins] of changes) setJoins(run.instrument, period, joins)
  // Se guardan con los dibujos del instrumento (Cort-a).
  if (changes.size) {
    const all: Record<string, number[]> = {}
    for (const period of ['day', 'week', 'month'] as const) {
      const joins = joinsOf(run.instrument, period)
      if (joins.length) all[period] = [...joins]
    }
    drawings.joinsChanged(run.instrument, all)
  }
  if (changes.size === 0)
    notify(
      step > 0 ? 'No profile to merge with the next one' : 'No merged profile under the cursor',
    )
}

/** Los datos de `tf` del run que se ve. La petición no se aborta (la pueden esperar varios
 *  gráficos): quien deje de esperarla, por su Load. */
function chartData(tf: Timeframe): Promise<ChartData> {
  let data = fetched.get(tf)
  if (!data) {
    const columns = [...new Set([...run!.curve.map((c) => c.column), ...run!.lineColumns])]
    data = getChart(run!.id, tf, columns).then(withWarmupVolumes)
    fetched.set(tf, data)
    const asked = data
    asked.catch((error: unknown) => {
      if (error instanceof ApiError && error.status === 413) return
      if (fetched.get(tf) === asked) fetched.delete(tf)
    })
  }
  return data
}

/** Abre un run con cada gráfico en su marco (Hd-19c, Cayi, 2026-12-06: comparar 4h y 15m sigue al
 *  cambiar de run) o, si no lo tiene aún (el principal sin nada guardado), en el del run; si pasa
 *  del tope de velas de la API, en el siguiente mayor que quepa (loadFitting). */
async function openRun(id: string) {
  runLoad?.abort()
  runLoad = new AbortController()
  const { signal } = runLoad
  // Lo que estuvieran cargando, del run de antes, ya no se pinta.
  for (const p of panels) p.startLoad()
  closePopover()
  const detail = await busy(getRun(id, signal))
  if (signal.aborted) return
  setQuoteCurrency(detail.quote_currency ?? NO_QUOTE)
  run = {
    id,
    instrument: detail.config.data.instrument,
    curve: curveOf(curveColumnsOf(detail.tables.equity ?? [], detail.metrics.hold_return)),
    lineColumns: runLineColumnsOf(detail.tables.equity ?? []),
    // Uno que no sea de la lista (ninguno, hoy), como el más fino: luego, el primero que quepa.
    bar: TIMEFRAMES.find((t) => t === detail.config.data.bar) ?? TIMEFRAMES[0],
    executionBar: detail.config.data.execution_bar ?? detail.config.data.bar,
    start: Date.parse(detail.config.data.start) / 1000,
    end: Date.parse(detail.config.data.end) / 1000,
  }
  attempt(drawings.setInstrument(run.instrument))
  fetched.clear()
  fetchedTpo.clear()
  fetchedVolume.clear()
  const { bar } = run
  const mainTf = await busy(firstFitting(main.tf() ?? bar))
  if (signal.aborted) return
  // Ya pedidos al buscar el marco: la línea de la liquidación de la ficha sale de sus `events`.
  const { events } = await chartData(mainTf)
  if (signal.aborted) return
  runInfo.innerHTML = runPanel(id, detail, events ?? [])
  runCard = { id, detail, events: events ?? [] }
  trades.setRun(id, detail)
  jumpToFills(null, null)
  // Los gráficos de ahora: mientras se esperaba pudo cerrarse uno o abrirse otro.
  await Promise.all(panels.map((p) => busy(loadFitting(p, p.tf() ?? bar, null, p.startLoad()))))
  if (signal.aborted) return
  showUrl()
  for (const p of panels) if (p !== main) sync.settle(p.group, main.group)
}

/** El primer marco, desde `tf`, cuyas velas caben en la API. */
async function firstFitting(tf: Timeframe): Promise<Timeframe> {
  for (const t of TIMEFRAMES.slice(TIMEFRAMES.indexOf(tf))) {
    try {
      await chartData(t)
      return t
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 413)) throw e
    }
  }
  throw new Error(`${run?.id}: no timeframe fits the API candle limit`)
}

/** Carga en `panel` el primer marco que quepa desde `tf` (el suyo o, si aún no tiene, el del run).
 *  Si es otro, el gráfico lo enseña sin olvidar el suyo, al que vuelve en un run donde quepa
 *  (Hd-19c, corrector-28), y la barra dice por qué (fallbacks); sin marco aún, el que cabe pasa a
 *  ser el suyo. */
async function loadFitting(panel: PricePanel, tf: Timeframe, view: View, load: Load) {
  const fitting = await firstFitting(tf)
  if (!(await loadPanel(panel, fitting, view, load))) return
  const own = panel.tf()
  if (own === null) setTf(panel, fitting)
  else if (own !== fitting) fallbacks.set(panel.id, { own, shown: fitting })
}

/** Carga un gráfico recién abierto desde `source` en su marco, `tf`, con la vista `view`
 *  (la de `source` antes de partir la pantalla) y, ya repartida, la misma ventana de tiempo que
 *  `source`. */
async function loadNew(panel: PricePanel, tf: Timeframe, view: View, source: PricePanel) {
  await busy(loadFitting(panel, tf, view, panel.startLoad()))
  // A dos fotogramas: los gráficos se enteran de su ancho nuevo (el reparto de Alt+N o de Multi
  // Chart) después; antes, `source` aún no tenía la ventana que le deja su ancho nuevo. Esperar al
  // aviso de tamaño de la librería (`timeScale().subscribeSizeChange`) no sería más firme: en filas
  // (Multi Chart "2-rows"), `source` no cambia de ancho y el aviso no llega, así que haría falta
  // además un plazo, que vuelve a depender del momento (corrector-28).
  await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))
  sync.adopt(panel.group, source.group)
  showUrl()
}

/** El primer y el último instante a la vista, que se conservan al cambiar de marco; null: el run
 *  entero. */
type View = [number, number] | null

/** Pinta en `panel` (y en la equity, si es el principal) los datos de `tf` con la vista `view`.
 *  Devuelve false si otra carga sustituyó a `load` o se abrió otro run. Lanza el ApiError de la
 *  API, como el 413 si son demasiadas velas. */
async function loadPanel(panel: PricePanel, tf: Timeframe, view: View, load: Load) {
  const shown = run!
  const data = await chartData(tf)
  // Otra carga, u otro run abierto mientras tanto, mandan.
  if (load.stale() || run !== shown) return false
  const next = shownFrom(shown.id, tf, shown.curve, data, liveStudies(), shown.executionBar)
  panel.draw(next, data.levels)
  levelsOf.set(panel.id, data.levels)
  // Con otro marco, la fila elegida puede tener sus dos fills en una vela o ya no.
  trades.relocate()
  if (panel === main) {
    drawEquity(next)
    pendingJump = null
  }
  for (const chart of [panel.chart, ...panel.group.glued]) keepView(chart, next.candles, view)
  showRow()
  warnings.set(panel.id, data.warnings)
  fallbacks.delete(panel.id)
  return true
}

/** Apunta en `panel` y en los params de su panel (los que guarda la disposición) su marco. */
function setTf(panel: PricePanel, tf: Timeframe) {
  panel.setTf(tf)
  // El del principal también en los params de su panel: así un panel de antes lo lee.
  if (panel === main) workspace.setParams(panel.id, { tf })
}

/** El nombre de un gráfico en la barra: "Chart 1" el principal, "Chart 2" price-2… */
const chartNumber = (id: string) => Number(id.split('-')[1] ?? 1)
const chartName = (id: string) => `Chart ${chartNumber(id)}`

/** Para un catch: un 413 de la API (demasiadas velas de `tf` para el run) dicho para la barra de
 *  estado, con el gráfico (`which`); lo demás, tal cual. */
const tooMany =
  (tf: Timeframe, which: string) =>
  (error: unknown): never => {
    if (!(error instanceof ApiError && error.status === 413)) throw error
    throw new Error(`${which}: ${tf} has too many candles for this run, pick a larger timeframe`)
  }

/** Pone a `panel` el marco `tf` sin mover lo que enseña. Si no cabe, lo dice y se queda como
 *  estaba. */
async function changeChartTf(panel: PricePanel, tf: Timeframe) {
  if (!run) return
  const load = panel.startLoad()
  const view = panel.chart.visibleTimes()
  const which = chartName(panel.id)
  if (!(await busy(loadPanel(panel, tf, view, load).catch(tooMany(tf, which))))) return
  setTf(panel, tf)
  sync.settle(panel.group)
  showUrl()
}

/** El run en su selector y en la URL, con el marco de cada gráfico (Cayi, nov-2026: el enlace los
 *  reabre). `charts` va siempre, también con uno solo (`charts=1h`): así un enlace de un gráfico
 *  no reabre los que haya guardados en otro navegador. */
function showUrl() {
  const query = urlQuery()
  if (!run || !query) return
  runSelect.value = run.id
  history.replaceState(null, '', `?${query}`)
  scheduleSave()
}

/** Lo que dice la URL: `run=…&charts=…`; null sin run o con un gráfico aún sin marco. */
function urlQuery(): string | null {
  const charts = chartStates()
  if (!run || !charts) return null
  return `run=${encodeURIComponent(run.id)}&charts=${tfsInOrder(charts).join(',')}`
}

/** Los avisos de cobertura de lo que enseña cada gráfico, por su id. */
const warnings = new Map<string, string[]>()
/** Los gráficos que enseñan otro marco que el suyo porque el suyo no cabe en el run (loadFitting),
 *  por id: el suyo y el que enseñan. Se borra al cargar otro marco o al cerrarlo. */
const fallbacks = new Map<string, { own: Timeframe; shown: Timeframe }>()
let loading = 0

/** Espera `work` diciendo en la barra que carga; al acabar todo, enseña los avisos. */
async function busy<T>(work: Promise<T>): Promise<T> {
  loading++
  setStatus('loading…', 'loading')
  try {
    return await work
  } finally {
    loading--
    if (!loading) showStatus()
  }
}

/** Los avisos de cobertura de todos los gráficos, sin repetir, y delante, por qué alguno enseña
 *  otro marco que el suyo, juntos los que caen del mismo al mismo ("Charts 1, 2: 1m has too many
 *  candles for this run, showing 1h"). Amarillos, como los de cobertura: el gráfico cargó bien. */
function showStatus() {
  if (loading) return
  const fell = new Map<string, number[]>()
  for (const [id, { own, shown }] of fallbacks) {
    const key = `${own} has too many candles for this run, showing ${shown}`
    fell.set(key, [...(fell.get(key) ?? []), chartNumber(id)])
  }
  const said = [...fell].map(([text, numbers]) => {
    const sorted = numbers.sort((a, b) => a - b)
    return `Chart${sorted.length > 1 ? 's' : ''} ${sorted.join(', ')}: ${text}`
  })
  const all = [...said, ...new Set([...warnings.values()].flat())]
  setStatus(all.join(' · '), all.length ? 'warning' : '')
}

/** `kind` va a data-kind (y a la clase, para el color): '', 'loading', 'warning' o 'error'. */
function setStatus(text: string, kind: '' | 'loading' | 'warning' | 'error') {
  status.textContent = text
  status.title = text // recortado si no cabe: entero al pasar el ratón
  status.className = `status ${kind}`
  status.dataset.kind = kind
  // Un error de carga no: maximizado, se ve entero (style.css).
  setBarAlerts('status', kind === 'warning' ? [{ text, severe: false }] : [])
}

/** Lo que deja el salto a las velas de una fila a cada lado de ellas, en velas: un 15 % de lo que
 *  las separa, y 3 como mínimo. */
const JUMP_MARGIN = { share: 0.15, bars: 3 }
/** Lo más ancha que deja la vista el salto: 4 veces lo que necesita la fila, y 80 velas como
 *  mínimo. Más ancha (el run entero de un SMA, miles de velas), la fila no se distinguiría. */
const JUMP_WIDEST = { times: 4, bars: 80 }

/** El gráfico al que salta el panel de trades: el principal, abierto aunque esté detrás de otra
 *  pestaña (de fábrica, Trades va delante de él: Hd-29), o, cerrado, el primero a la vista, con
 *  datos. */
const jumpTarget = () =>
  main.shown() && workspace.isOpen('price')
    ? main
    : panels.find((p) => p.shown() && p.chart.element.checkVisibility())

/** Dónde caen los fills `entry` y `exit` en el gráfico del salto (`jumpTarget`), con sus datos de
 *  ahora: la `time` que manda /chart con cada uno (buscada por su posición o su instante,
 *  `candleOfFill`), nunca una cuenta propia. No mueve nada. null sin entrada o sin ese gráfico. */
function landingOf(entry: FillRef | null, exit: FillRef | null): Jumped | null {
  const shown = entry ? jumpTarget()?.shown() : null
  if (!entry || !shown) return null
  return {
    entry: candleOfFill(shown, entry),
    exit: exit ? candleOfFill(shown, exit) : null,
    tf: shown.tf,
  }
}

/** Rodea con un anillo, en todos los gráficos de precio, las velas de los fills `entry` y `exit`
 *  (los de una fila del panel de trades) y lleva a ellas el del salto (`jumpTarget`), como tras
 *  Ctrl+arrastrar: con AUTO, y los 🔗 a la misma ventana de tiempo (`jumpRange`); si no se ve, al
 *  volver a verse (`pendingJump`). Sin fills, quita los anillos. */
function jumpToFills(entry: FillRef | null, exit: FillRef | null) {
  marked = [entry, exit].filter((r): r is FillRef => r !== null)
  for (const p of panels) p.mark(marked)
  pendingJump = null
  const target = jumpTarget()
  const shown = target?.shown()
  const landed = landingOf(entry, exit)
  if (!target || !shown || !landed) return
  const at = [landed.entry, landed.exit].flatMap((t) => {
    const k = t === null ? undefined : shown.position.get(t)
    return k === undefined ? [] : [k]
  })
  if (!at.length) return
  const range = jumpRange(Math.min(...at), Math.max(...at), target.chart.range())
  if (target.chart.element.checkVisibility()) sync.spanned(target.chart, range)
  // El principal, detrás de otra pestaña: por la equity si se ve (va pegada a él y tiene sus
  // mismas velas) o, si no, cuando se vea.
  else if (equity.element.checkVisibility()) sync.spanned(equity, range)
  else pendingJump = range
}

/** La ventana del salto a las velas de los puestos `a` ≤ `b`, centrada en ellas: conserva el ancho
 *  de `current` si caben y no se pierden en él (JUMP_WIDEST); si no, lo justo para verlas con su
 *  margen (JUMP_MARGIN). En puestos de vela, como `range()`. */
function jumpRange(a: number, b: number, current: BarRange | null): BarRange {
  const margin = Math.max(JUMP_MARGIN.bars, (b - a) * JUMP_MARGIN.share)
  const needed = b - a + 2 * margin
  const widest = Math.max(needed * JUMP_WIDEST.times, JUMP_WIDEST.bars)
  const width = Math.min(Math.max(current ? current.to - current.from : 0, needed), widest)
  const middle = (a + b) / 2
  return { from: middle - width / 2, to: middle + width / 2 }
}

/** La raya de la parada del grid en la equity, si se ven las marcas (el 👁 de "Marks"). */
function equityStops(view: Shown) {
  equity.setStops(stopTimes(marksSeen(view) ? view.events : []))
}
// El 👁 de "Marks", tras rehacer el principal (que se apuntó antes).
onStudiesChange(() => {
  const view = main.shown()
  if (view) equityStops(view)
})

/** Pinta en la equity la curva de `view`, con las mismas velas, huecos, velas reconstruidas y raya
 *  de la parada que el precio. */
function drawEquity(view: Shown) {
  // Una cruz puesta con los datos anteriores quedaría en otro instante que la del precio.
  equity.setCursor(null)
  equity.setBand(null)
  equity.setGaps([...view.gaps.keys()])
  equityStops(view)
  equity.setReconstructed(reconstructedRanges(view))
  equity.setData(
    view.candles.map((c) => c.time),
    view.curve.map(({ column, title, color, labelColor, pane, format, worst, reference }) => ({
      title,
      color,
      labelColor,
      pane,
      format: chartFormat(format),
      values: view.series[column],
      unfused: worst,
      reference,
    })),
  )
  equitySavedAuto.drawn()
}

// Para la prueba en un navegador sin cabeza (web/smoke.mjs): `price` es el gráfico principal y
// `charts()`, todos los de precio, con su marco.
Object.assign(window, {
  cayiPanel: {
    price: main.chart,
    equity,
    helpText,
    helpColumns,
    schemaKeys,
    // Para registrar fichas de prueba (claves 'test:…'), que no dependen del largo de las de hoy.
    setHelp,
    trades: trades.state,
    charts: () =>
      panels.map((p) => ({
        id: p.id,
        chart: p.chart,
        tf: p.shown()?.tf ?? null,
        run: p.shown()?.runId ?? null,
        // Su marco, también mientras carga otro o si enseña otro porque el suyo no cabe en el
        // run (el que enseña es `tf`).
        wanted: p.tf(),
        open: workspace.isOpen('price'),
        // El activo de la sección (MC-0) y su puesto en ella, del 1 al 4.
        active: p.id === section.active(),
        slot: section.order().indexOf(p.id) + 1,
        // Su leyenda: recogida o abierta, y si es lo automático o lo eligió la persona.
        legend: p.legend(),
      })),
    // La disposición de Multi Chart de la sección (Hd-28, MC-0).
    chartLayout: () => section.layout().id,
    // Lo que copiaría el ⧉ del panel `id` (un gráfico, por su id; sin él, el activo, y en la
    // sección, su activo), sin el portapapeles (Hd-24): { text, rows, note? } o { error }.
    copyText: (id?: string) => panelText(id ?? activeCopyTarget()),
    activePanel: () => workspace.activePanel(),
    // Si hay un panel maximizado y si está la pantalla completa del navegador (⛶).
    maximized: () => workspace.maximized(),
    fullscreen: inFullscreen,
    // Los dibujos (Dib3): lo que tiene el almacén y lo que pinta cada gráfico.
    drawings: {
      summary: () => drawings.summary(),
      list: () => drawings.drawings(),
      painted: () => panels.map((p) => ({ id: p.id, painted: p.chart.drawings().painted() })),
      // La herramienta armada en cada gráfico (la regla del activo: la del primer clic, sola).
      tools: () => panels.map((p) => p.chart.drawings().tool()),
      // Las cajas: sus números (los de la ruta), su ficha y los avisos del borde de cada gráfico.
      boxes: () =>
        boxes.rows().map((r) => ({
          id: r.drawing.id,
          numbers: r.numbers instanceof Error ? { error: r.numbers.message } : r.numbers,
        })),
      boxesPending: () => boxes.pending(),
      selection: () => [...drawings.selection()],
      boxEdges: () => panels.map((p) => p.chart.drawings().boxEdges()),
      settled: () => drawings.settled(),
    },
  },
})

/** Espera una carga y, si falla, lo dice en la barra. Una abortada no es un fallo: la sustituyó
 *  otra. */
function attempt(load: Promise<void>) {
  load.catch((error: unknown) => {
    if (error instanceof DOMException && error.name === 'AbortError') return
    setStatus(error instanceof Error ? error.message : String(error), 'error')
    if (run) runSelect.value = main.shown()?.runId ?? run.id // el selector, el run que se ve
  })
}

/** Cada cuánto se vuelven a pedir los avisos de los datos: su edad crece con el panel abierto. */
const DATA_WARNINGS_EVERY_MS = 10 * 60 * 1000

/** Enseña en la barra los avisos de los datos, que no dependen del run (/api/warnings), con el
 *  aviso entero de título en su ayuda (que escribe freshness.py): en una ventana estrecha, el de
 *  la barra se recorta. Si no se pueden pedir, deja los que había: el fallo ya lo dirá lo demás. */
async function showDataWarnings() {
  const found = await getDataWarnings().catch(() => null)
  if (!found) return
  setBarAlerts(
    'data',
    found.map(({ text }) => ({ text, severe: true })),
  )
  dataWarnings.replaceChildren(
    ...found.map(({ code, text, help }) => {
      const span = document.createElement('span')
      span.dataset.help = `data:${code}`
      span.textContent = text
      setHelp(span.dataset.help, {
        title: text,
        text: `${help} El aviso se vuelve a mirar cada ${DATA_WARNINGS_EVERY_MS / 60000} minutos.`,
        glossary: 'Grabar lo que la fuente no guarda',
      })
      return span
    }),
  )
}

/** Cada cuánto se vuelve a pedir el estado del servidor: lo que lo guarda el panel (health.py). */
const SERVER_EVERY_MS = 60 * 1000

/** Si hay una petición a /api/server en curso, y cuándo toca la siguiente. */
let serverAsking = false
let serverNext: number | undefined

/** Vuelve a preguntar por el servidor al volver a esta pestaña. */
function showServerOnReturn() {
  if (document.visibilityState === 'visible') void showServer()
}

/** Enseña en la barra el estado del servidor (/api/server), con su ayuda, y programa la siguiente
 *  vez. Sin badge configurado, nada, y no vuelve a preguntar: la variable solo se lee al arrancar
 *  el panel. Si no se puede pedir, "? server", como si Healthchecks.io no respondiera: lo de antes
 *  ya no se sabe. Nunca hay dos a la vez, para que no lleguen desordenadas. */
async function showServer() {
  if (serverAsking) return
  serverAsking = true
  clearTimeout(serverNext)
  const found = await getServer().catch(() => undefined)
  serverAsking = false
  server.hidden = found === null
  if (found === null) {
    setBarAlerts('server', [])
    document.removeEventListener('visibilitychange', showServerOnReturn)
    return
  }
  serverNext = window.setTimeout(showServer, SERVER_EVERY_MS)
  const { status, text, help } = found ?? {
    status: 'unknown',
    text: '? server',
    help: 'Ahora no se sabe: el panel no responde.',
  }
  server.textContent = text
  server.className = `server ${status}`
  setBarAlerts('server', status === 'up' ? [] : [{ text, severe: status === 'down' }])
  server.dataset.help = 'bar:server'
  setHelp(server.dataset.help, {
    title: text,
    text: `${help} Se vuelve a mirar cada minuto o dos y al volver a esta pestaña.`,
  })
}

attempt(start())
void showDataWarnings()
setInterval(showDataWarnings, DATA_WARNINGS_EVERY_MS)
void showServer()
document.addEventListener('visibilitychange', showServerOnReturn)
