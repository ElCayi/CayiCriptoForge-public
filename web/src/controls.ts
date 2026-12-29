// Los controles de los gráficos: lo que hace el ratón, lo que hace cada atajo de teclado (sus
// teclas y cuándo cuentan, en keys.ts; aquí, `actions` en bindControls), el leader (leader.ts), la
// lista de los controles (la del botón ? y Space ?) y los botones LOG, AUTO, ✛ y 🔗. La rueda, el
// arrastre y el doble clic los atiende la capa de gráficos (charts/); aquí, lo que coordina varios
// gráficos.
//
// Flechas, Inicio, Fin y las teclas sueltas actúan solo con el ratón encima (si no, las flechas
// desplazan la ficha del run; decisión de Cayi). Con varios gráficos, una sola regla (MC-0, ronda
// 9): mirar no activa (la rueda, las flechas, Inicio y Fin, la cruz, Alt+C, la regla y juntar o
// partir perfiles van al gráfico bajo el ratón sin cambiar el activo); mandar sí (un clic, un
// arrastre o abrir el leader hacen activo el gráfico bajo el ratón, y lo elegido en el leader va a
// él); los demás Alt+ van siempre al activo.

import type { BarRange, TimeChart } from './charts'
import { endAt, panBars, panSteps, startAt, zoomSteps } from './charts/range'
import { button } from './dom'
import { TOOLS } from './drawing/model'
import { escapeHtml, setHelp } from './help'
import {
  bindClipboard,
  bindShortcuts,
  type ClipboardOptions,
  covered,
  KEY_LIST,
  k,
  keyLabel,
  keyLabels,
  keyText,
  looseLabels,
  SHORTCUTS,
  type ShortcutAction,
  type ShortcutActions,
  type ShortcutName,
} from './keys'
import { createLeader } from './leader'
import type { PanelSpec, Workspace } from './workspace'

setHelp('chart:log', {
  title: `LOG (${k('view.log')})`,
  text: 'Escala logarítmica del eje de precios, sí o no; de fábrica, sí.',
  blocks: [
    {
      title: 'Cómo se lee',
      rows: [
        ['encendida', 'la misma altura es el mismo %: un +10% mide igual a 4,000 que a 100,000'],
        [
          'franjas de debajo',
          'no cambian: siempre en lineal (volumen, %B, distancia a la liquidación)',
        ],
      ],
    },
  ],
})
setHelp('chart:auto', {
  title: `AUTO (${k('view.auto')})`,
  text: 'El eje de precios se ajusta solo a lo que se ve.',
  blocks: [
    {
      title: 'Quién la cambia',
      rows: [
        ['arrastrar el eje', 'la apaga y deja los precios quietos; apagarla aquí, también'],
        [`${k('view.reset')}, doble clic, Ctrl+arrastrar`, 'la encienden'],
        ['vista libre', 'Alt+rueda o Alt+arrastre: la apaga mientras dura'],
      ],
    },
  ],
})

setHelp('chart:cross', {
  title: 'Crosshair sync (✛)',
  text:
    'Encendido, comparte la cruz con los demás gráficos de precio con ✛; la equity, siempre con ' +
    'el principal.',
  blocks: [
    {
      title: 'Dónde cae',
      rows: [
        ['otro marco', 'en la vela con el instante del ratón'],
        ['de uno mayor', 'en la apertura de su vela, con una franja tenue que cubre lo que dura'],
        ['—', 'en la leyenda, en vez de la última vela: aquí no la hay', 'sin vela'],
      ],
    },
  ],
})
setHelp('chart:link', {
  title: 'Position sync (🔗)',
  text:
    'Lleva el borde derecho de los gráficos de precio con 🔗 al mismo instante, cada uno con su ' +
    'zoom.',
  blocks: [
    {
      title: 'Con los demás',
      rows: [
        ['arrastrar, flechas', 'los mueven también'],
        ['rueda', 'amplía solo este; Ctrl+rueda, todos'],
        ['Ctrl+arrastrar', 'todos al mismo tramo, con AUTO'],
        ['apagado', 'se mueve solo: para otra fecha'],
        ['Equity', 'siempre pegada al principal'],
      ],
    },
  ],
})

setHelp('chart:free', {
  title: 'FREE',
  text:
    'Vista libre, para mirar un detalle de cerca: Alt+rueda o Alt+arrastre han movido los ' +
    'precios de este gráfico sin perder su escala (AUTO o la de arrastrar el eje).',
  blocks: [
    {
      title: 'Para volver',
      rows: [
        ['clic aquí', 'vuelve a su escala'],
        ['navegar sin Alt', 'en cualquier gráfico, vuelven todos'],
        ['arrastrar el eje', 'se queda con la escala de ahora'],
      ],
    },
  ],
})

setHelp('controls', {
  title: `Controls (${k('app.shortcuts')})`,
  text: 'La lista de todo lo que hacen el ratón y el teclado: ampliar, desplazar, escalas y atajos.',
  blocks: [
    { title: 'Se cierra', text: `con un clic en ella, Esc, el botón ? o ${k('app.shortcuts')}.` },
  ],
})

/** Lo que hace el ratón en los gráficos, para la lista de los controles. */
const MOUSE = [
  { label: 'Wheel', description: 'Zoom in / out, the last candle in view stays' },
  { label: 'Shift+wheel, drag', description: 'Pan' },
  { label: 'Ctrl+wheel', description: 'Zoom all the linked (🔗) charts at once' },
  {
    label: 'Ctrl+drag',
    description:
      'Zoom to the span dragged over, AUTO on; the equity and the linked (🔗) too (Esc cancels)',
  },
  { label: 'Alt+wheel', description: 'Free view: zoom time and prices around the cursor' },
  { label: 'Alt+drag', description: 'Free view: pan time and prices' },
  { label: 'FREE', description: 'Back from the free view (also any move without Alt)' },
  { label: 'Drag the price axis', description: 'Scale prices (AUTO off); double-click it: AUTO' },
  { label: 'Double-click', description: 'Reset: the whole run' },
  { label: 'Drag a pane line', description: 'Resize the strips beside it (kept, also on reload)' },
  { label: 'Double-click a pane line', description: 'Default pane heights (90 px)' },
  { label: 'Shift+click', description: 'Copy the candle under the cursor' },
  { label: 'LOG, AUTO', description: 'Logarithmic / automatic price scale on/off' },
  {
    label: '✛, 🔗',
    description: 'Share the crosshair / the position with the other charts on/off (with 2 or more)',
  },
  { label: 'Drag a tab, a panel edge', description: 'Move a panel, resize it' },
  {
    label: '⤢ on a tab bar, or on the row of a maximized Chart',
    description: `Maximize that panel to the whole window, or restore it, like ${k('panel.maximize')}`,
  },
  {
    label: '⛶ beside it',
    description: 'Full screen of the browser, only while maximized',
  },
  { label: 'Alt+click a button, a tab', description: 'Its help, instead of what it does' },
]

/** Lo que se mueve el ratón entre apretar y soltar sin que deje de ser un clic. */
const CLICK_SLOP = 4

const toggleLog = (chart: TimeChart) => chart.setLogScale(!chart.logScale())
const toggleAuto = (chart: TimeChart) => chart.setAutoScale(!chart.autoScaled())

/** Cómo se escriben en la lista las teclas de `names` (una fila): las primeras de cada uno, luego
 *  las segundas…: 'Alt++ Alt+−, + −'. */
function rowLabel(names: readonly ShortcutName[]): string {
  // Sin tecla propia (app.shortcuts), su camino en el leader: 'Space ?'.
  const labels = names.map((n) => (keyLabels(n).length ? keyLabels(n) : [keyLabel(n)]))
  const most = Math.max(...labels.map((l) => l.length))
  return Array.from({ length: most }, (_, i) =>
    labels
      .map((l) => l[i])
      .filter(Boolean)
      .join(' '),
  ).join(', ')
}

/** La lista de los atajos (la del botón ?, o Space ?): el ratón, las teclas y, al final, las
 *  reservadas. Se pinta al abrirse, con las teclas de ese momento. */
function listHtml(): string {
  const rows = (items: { label: string; description: string }[]) =>
    items
      .map((s) => `<tr><th>${escapeHtml(s.label)}</th><td>${escapeHtml(s.description)}</td></tr>`)
      .join('')
  const keys = KEY_LIST.map(({ names, description }) => ({
    label: names[0] === 'leader' ? `${rowLabel(names)} (on a chart)` : rowLabel(names),
    description: description ?? SHORTCUTS[names[0]].description,
  }))
  const reserved = (Object.keys(SHORTCUTS) as ShortcutName[])
    .filter((n) => 'reserved' in SHORTCUTS[n])
    .map((n) => ({ label: rowLabel([n]), description: SHORTCUTS[n].description }))
  const loose = looseLabels().join(', ')
  const mouse = MOUSE.map((m) => ({ label: keyText(m.label), description: keyText(m.description) }))
  return `<h4>Mouse</h4><table>${rows(mouse)}</table>
  <h4>Keyboard</h4><table>${rows(keys)}</table>
  ${reserved.length ? `<h4>Reserved (nothing yet)</h4><table class="muted">${rows(reserved)}</table>` : ''}
  <p class="muted">Arrows, Home, End and the keys without Alt (${escapeHtml(loose)}) act on the
  chart under the mouse (elsewhere they do what they usually do), and so do Alt+C and merging or
  splitting profiles, without making it active. A click, a drag or Space make the chart under the
  mouse the active one (outlined); the other Alt shortcuts act on the active chart.</p>
  <p class="muted">With a drawing selected, its keys (Delete, Enter, Ctrl+C, X and D, the arrows) act
  on it wherever the mouse is, except while typing in a field.</p>`
}

/** Un botón de la escala: `name` es su clase CSS y su ayuda ('chart:log'). */
export function scaleButton(label: string, name: string, onClick: () => void): HTMLButtonElement {
  const b = button(label, '', onClick)
  b.className = name
  b.dataset.help = `chart:${name}`
  return b
}

/** LOG y AUTO de un gráfico: abajo a la derecha, bajo el eje de tiempo, como en TradingView.
 *  Encendidos según su escala, la cambie quien la cambie. Delante, FREE mientras dura la vista
 *  libre, para devolverla con un clic, y antes, `before` (los de la sincronía). */
export function scaleButtons(chart: TimeChart, ...before: HTMLElement[]): HTMLElement {
  const bar = document.createElement('div')
  bar.className = 'scale-buttons'
  const free = scaleButton('FREE', 'free', () => chart.endFree())
  const log = scaleButton('LOG', 'log', () => toggleLog(chart))
  const auto = scaleButton('AUTO', 'auto', () => toggleAuto(chart))
  free.hidden = true
  chart.onScaleChange(() => {
    free.hidden = !chart.free()
    for (const [b, on] of [
      [log, chart.logScale()],
      [auto, chart.autoScaled()],
    ] as const) {
      b.classList.toggle('on', on)
      b.setAttribute('aria-pressed', String(on))
    }
  })
  bar.append(...before, free, log, auto)
  return bar
}

/** El botón FREE de un gráfico de precio de la sección, en su esquina: solo mientras dura su vista
 *  libre, para devolverla con un clic (la fila de la sección es del activo, y la vista libre se
 *  pone con la rueda, en el gráfico bajo el ratón). */
export function freeButton(chart: TimeChart): HTMLElement {
  const free = scaleButton('FREE', 'free', () => chart.endFree())
  free.classList.add('chart-free')
  free.hidden = true
  chart.onScaleChange(() => {
    free.hidden = !chart.free()
  })
  return free
}

/** Lo que los controles necesitan de la página. */
export interface ControlsOptions {
  /** Los gráficos que hay ahora, abiertos o no, el de precio principal primero. Los que se crean
   *  después, con bindChart. */
  charts(): TimeChart[]
  /** El activo: al que van los Alt+ (el de la sección o, si se mandó en ella o la tapa, la
   *  equity). */
  activeChart(): TimeChart
  /** Se manda en `chart` (un clic, un arrastre, el leader): pasa a ser el activo. */
  activate(chart: TimeChart): void
  panels: PanelSpec[]
  workspace: Workspace
  /** Donde se enseña la lista de los controles (el botón ?, Space ?). */
  list: HTMLElement
  /** Cuántas velas enseña `chart` (0 sin datos), para Fin. */
  candleCount(chart: TimeChart): number
  /** La persona ha puesto `range` en `chart` con el teclado: que lo sigan los demás. */
  moved(chart: TimeChart, range: BarRange): void
  copyCandle(chart: TimeChart): void
  /** Copia el enlace de lo que enseña el gráfico principal (view.copyLink). */
  copyView(): void
  /** Copia en texto el panel activo, como su ⧉ (view.copyPanel). */
  copyPanel(): void
  /** Pasa `chart` al marco anterior (-1) o al siguiente (+1). */
  stepTimeframe(chart: TimeChart, step: number): void
  /** Abre otro gráfico de precio junto al activo de la sección. */
  openChart(): void
  /** Abre o cierra el menú Multi Chart de la sección (Hd-28). */
  layoutCharts(): void
  /** Agranda el activo dentro de la sección, o vuelve a la rejilla (Focus, MC-2). */
  toggleFocus(): void
  /** Pone o quita la pantalla completa del navegador (⛶), con un panel maximizado. */
  toggleFullscreen(): void
  /** Abre o recoge la leyenda del gráfico activo de la sección. */
  toggleLegend(): void
  /** Cierra `chart`, el activo: la equity, si se mandó en ella o tapa la sección; si no, el
   *  gráfico activo de la sección. */
  closeChart(chart: TimeChart): void
  /** Abre o cierra el menú de opciones ⚙. */
  toggleOptions(): void
  /** Abre o cierra la lista de "ƒx Indicators" del gráfico activo de la sección. */
  toggleIndicators(): void
  /** Junta el perfil bajo el cursor de `chart` con el siguiente (+1) o deshace su última unión
   *  (-1) (joins.ts). */
  joinProfiles(chart: TimeChart, step: 1 | -1): void
  /** Arma la herramienta de dibujo `kind` (drawing/model.ts) en todos los gráficos; con `sticky`,
   *  se queda armada tras cada dibujo. */
  drawTool(kind: string, sticky: boolean): void
  /** Lo que el teclado hace con los dibujos seleccionados (docs/panel.md, R0). */
  selection: SelectionActions
  /** Deshace o rehace el último cambio de los dibujos (Dh-1). */
  undoDrawing(): void
  redoDrawing(): void
  /** Esc en los dibujos (R5): el punto a medias, la herramienta, la selección; false si nada. */
  escapeDrawing(): boolean
  /** Las utilidades de la barra de dibujo (drawing/bar.ts). */
  drawUtility(
    name: 'ruler' | 'magnet' | 'magnetStrong' | 'stay' | 'lockAll' | 'hideAll' | 'deleteAll',
  ): void
}

/** Lo que el teclado hace con los dibujos seleccionados; cada cosa, un paso del deshacer. */
export interface SelectionActions extends ClipboardOptions {
  remove(): void
  duplicate(): void
  /** Por dónde se mueven los que se ven. */
  moves(): { time: boolean; price: boolean }
  /** Si hay uno solo y se ve: el que tiene ajustes que abrir. */
  single(): boolean
  settings(): void
  /** Los mueve `bars` velas y `steps` pasos de precio, o diez veces eso (`big`); `repeat`, la tecla
   *  sigue apretada. */
  move(bars: number, steps: number, big: boolean, repeat: boolean): void
}

export interface Controls {
  /** Todo el run a la vista en todos los gráficos, para el botón Reset. */
  resetView(): void
  /** Abre o cierra la lista de los controles, para el botón ?. */
  toggleList(): void
  /** Atiende el ratón de un gráfico creado después de bindControls. */
  bindChart(chart: TimeChart): void
}

/** Atiende el ratón y el teclado de los gráficos, con el leader, y la lista de los controles. */
export function bindControls(o: ControlsOptions): Controls {
  const { list, activeChart } = o
  const hovered = () => o.charts().find((c) => c.hovered())
  /** Al que van las teclas de mirar: el gráfico bajo el ratón o, sin él, el activo. */
  const looked = () => hovered() ?? activeChart()
  const overChart = () => hovered() !== undefined
  /** Navegar sin Alt devuelve la escala de precios de antes de la vista libre, en todos los
   *  gráficos (decisión de Cayi: una sola regla). */
  const endFree = () => {
    for (const chart of o.charts()) chart.endFree()
  }
  /** Mueve la vista del gráfico bajo el ratón, y los demás le siguen (sync.ts). */
  const moveView = (change: (r: BarRange) => BarRange) => {
    const chart = looked()
    const r = chart.range()
    if (!r) return
    const next = change(r)
    endFree()
    chart.setRange(next)
    o.moved(chart, next)
  }
  const resetView = () => {
    for (const chart of o.charts()) chart.reset()
  }
  const toggleList = () => {
    if (list.hidden) list.innerHTML = listHtml()
    list.hidden = !list.hidden
  }

  const bindChart = (chart: TimeChart) => {
    chart.onPlainMove(endFree)
    // Mandar activa: un clic o un arrastre en su recuadro entero (`.host`: la leyenda y sus botones,
    // encima del gráfico) y no solo en el lienzo.
    const area = chart.element.closest('.host') ?? chart.element
    const keepsActive = (e: Event) =>
      e.target instanceof Element && e.target.closest('[data-keeps-active]') !== null
    area.addEventListener('pointerdown', (e) => keepsActive(e) || o.activate(chart), true)
    // Shift+arrastrar desplaza el gráfico y acaba también en un click: ese no copia.
    let down = { x: 0, y: 0 }
    chart.element.addEventListener('pointerdown', (e) => (down = { x: e.clientX, y: e.clientY }))
    chart.element.addEventListener('click', (e) => {
      const still = Math.hypot(e.clientX - down.x, e.clientY - down.y) <= CLICK_SLOP
      if (e.shiftKey && still) o.copyCandle(chart)
    })
  }
  for (const chart of o.charts()) bindChart(chart)

  const panel = (id: string) => ({ run: () => o.workspace.toggle(id) })
  const step = (change: (r: BarRange) => BarRange) => ({ run: () => moveView(change) })
  const move = (bars: number, steps: number, big: boolean): ShortcutAction => ({
    run: (repeat = false) => o.selection.move(bars, steps, big, repeat),
  })
  const actions: ShortcutActions = {
    'panel.price': panel('price'),
    'panel.equity': panel('equity'),
    'panel.run': panel('run'),
    'panel.trials': panel('trials'),
    'panel.trades': panel('trades'),
    'panel.maximize': { run: () => o.workspace.toggleMaximize() },
    'view.fullscreen': { run: () => o.toggleFullscreen() },
    'view.reset': { run: resetView },
    'view.auto': { run: () => toggleAuto(activeChart()) },
    'view.log': { run: () => toggleLog(activeChart()) },
    'view.copyCandle': { run: () => o.copyCandle(looked()) },
    'view.copyLink': { run: () => o.copyView() },
    'view.copyPanel': { run: () => o.copyPanel() },
    'chart.smallerTf': { run: () => o.stepTimeframe(activeChart(), -1) },
    'chart.largerTf': { run: () => o.stepTimeframe(activeChart(), 1) },
    'chart.new': { run: () => o.openChart() },
    'chart.close': { run: () => o.closeChart(activeChart()) },
    'chart.layouts': { run: () => o.layoutCharts() },
    'chart.focus': { run: () => o.toggleFocus() },
    'view.legend': { run: () => o.toggleLegend() },
    'view.panLeft': step((r) => panSteps(r, -1)),
    'view.panRight': step((r) => panSteps(r, 1)),
    'view.stepLeft': step((r) => panBars(r, -1)),
    'view.stepRight': step((r) => panBars(r, 1)),
    'view.zoomIn': step((r) => zoomSteps(r, -1)),
    'view.zoomOut': step((r) => zoomSteps(r, 1)),
    // Cada vela ocupa media posición a cada lado de la suya.
    'view.start': step((r) => startAt(r, -0.5)),
    'view.end': step((r) => endAt(r, o.candleCount(looked()) - 0.5)),
    'profile.merge': { run: () => o.joinProfiles(looked(), 1) },
    'profile.split': { run: () => o.joinProfiles(looked(), -1) },
    'app.options': { run: () => o.toggleOptions() },
    'chart.indicators': { run: () => o.toggleIndicators() },
    'app.shortcuts': { run: toggleList },
    // Abrir el leader manda: el gráfico bajo el ratón pasa a activo, y lo elegido va a él.
    leader: {
      run: () => {
        const under = hovered()
        if (under) o.activate(under)
        leader.open(activeChart().element.parentElement ?? document.body)
      },
    },
    'app.close': {
      // Primero la lista; si no, un paso atrás en los dibujos (R5). Sin nada, sigue su camino.
      // Con algo abierto encima, Esc lo cierra, y nada más.
      when: () => !list.hidden || (!covered() && o.escapeDrawing()),
      run: () => (list.hidden = true),
    },
    ...drawActions(o),
    'draw.delete': { run: () => o.selection.remove() },
    'draw.duplicate': { run: () => o.selection.duplicate() },
    'draw.settings': { when: () => o.selection.single(), run: () => o.selection.settings() },
    'draw.left': move(-1, 0, false),
    'draw.right': move(1, 0, false),
    'draw.up': move(0, 1, false),
    'draw.down': move(0, -1, false),
    'draw.left10': move(-1, 0, true),
    'draw.right10': move(1, 0, true),
    'draw.up10': move(0, 1, true),
    'draw.down10': move(0, -1, true),
    'draw.ruler': { run: () => o.drawUtility('ruler') },
    'draw.magnet': { run: () => o.drawUtility('magnet') },
    'draw.magnetStrong': { run: () => o.drawUtility('magnetStrong') },
    'draw.stay': { run: () => o.drawUtility('stay') },
    'draw.lockAll': { run: () => o.drawUtility('lockAll') },
    'draw.hideAll': { run: () => o.drawUtility('hideAll') },
    'draw.deleteAll': { run: () => o.drawUtility('deleteAll') },
    'edit.undo': { run: () => o.undoDrawing() },
    'edit.redo': { run: () => o.redoDrawing() },
  }
  const leader = createLeader(
    (name) => {
      const action = actions[name as keyof ShortcutActions]
      if (!action || action.when?.() === false) return
      action.run()
    },
    (name) => 'reserved' in SHORTCUTS[name],
  )
  bindShortcuts(actions, leader, overChart, () => ({
    selected: o.selection.selected(),
    moves: o.selection.moves(),
  }))
  bindClipboard(o.selection)
  // Pintada ya, para quien la lea cerrada (la prueba en el navegador); se repinta al abrirla.
  list.innerHTML = listHtml()
  list.addEventListener('click', () => (list.hidden = true))
  return { resetView, toggleList, bindChart }
}

/** Los atajos de las herramientas de dibujo: `draw.<name>` arma una para un dibujo y
 *  `draw.<name>Keep`, para que se quede armada (R3). */
function drawActions(o: ControlsOptions) {
  const out: Record<string, ShortcutAction> = {}
  for (const tool of TOOLS) {
    out[`draw.${tool.name}`] = { run: () => o.drawTool(tool.kind, false) }
    out[`draw.${tool.name}Keep`] = { run: () => o.drawTool(tool.kind, true) }
  }
  return out as Pick<ShortcutActions, `draw.${string}` & keyof ShortcutActions>
}

/** El botón ? del header (el icono help de Material Symbols, en style.css): abre o cierra la lista
 *  de los controles con `toggleList`. */
export function controlsButton(toggleList: () => void): HTMLButtonElement {
  const b = button('', '', toggleList)
  b.className = 'controls-button header-icon'
  b.setAttribute('aria-label', `Controls (${keyText(k('app.shortcuts'))})`)
  b.dataset.help = 'controls'
  return b
}
