// La sección Chart:
// el panel Chart de dockview ('price') es una sección con una fila
// de controles arriba, el sitio de la barra de dibujo a la izquierda (vacío hasta que llegue) y una
// rejilla de 1 a 4 gráficos sin pestañas, con separadores que se arrastran. Uno es el activo (borde
// en el acento, con dos o más), el que manda la fila y los Alt+.
//
// La rejilla es la de dockview sin pestañas (GridviewComponent): las 11 disposiciones del menú son
// su árbol de divisiones (multichart.ts, slotTree) y Focus agranda el activo con su maximizado, que
// recuerda los tamaños de los demás. El activo lo lleva la sección, no la rejilla (la suya sigue al
// foco del teclado), y lo que se guarda va en formato propio (SectionState, saved.ts): partes y no
// píxeles. Los gráficos los crea y los carga main.ts; aquí solo se colocan.

import {
  GridviewComponent,
  GridviewPanel,
  type IFrameworkPart,
  Orientation,
  type SerializedDockview,
} from 'dockview-core'
import { holdWhileDragged } from './groupsizes'
import {
  CHART_MIN_WIDTH,
  type ChartLayout,
  evenParts,
  gridJson,
  layoutById,
  partsFit,
  partsOf,
  type SlotTree,
  slotTree,
  squeezedIn,
  treeMinimum,
} from './multichart'
import { SECTION_ROW } from './pageheight'
import type { SectionState } from './saved'

/** El ancho de la barra de dibujo (`.draw-bar`, drawing/bar.ts), a la izquierda de la sección:
 *  36 px y el aire de cada lado, con botones de 34 (barra-diseno.md §1). Plegada (« ), una
 *  pestaña de DRAW_BAR_FOLDED. Lo mismo en style.css. */
export const DRAW_BAR = 44
export const DRAW_BAR_FOLDED = 12

/** La disposición `id` del menú o, si no es ninguna, la de un gráfico. */
const layoutOrOne = (id: string): ChartLayout => layoutById(id) ?? layoutById('1')!

/** Un gráfico de la rejilla: su contenido (`content`, el del gráfico de precio de main.ts) dentro
 *  de su celda. */
class Cell extends GridviewPanel {
  constructor(id: string, content: HTMLElement) {
    super(id, 'chart')
    this.element.classList.add('section-cell')
    this.element.append(content)
  }
  protected getComponent(): IFrameworkPart {
    return { update: () => {}, dispose: () => {} }
  }
}

/** Lo que la sección necesita de main.ts. */
export interface SectionOptions {
  /** El contenido del gráfico `id`. */
  content(id: string): HTMLElement
  /** El alto mínimo del gráfico `id`, sin pestaña ni fila; con `squeezed`, el de cuando comparte
   *  su columna con otro (Hd-28a). */
  minimumOf(id: string, squeezed: boolean): number
  /** Avisa de un cambio que se guarda: otra disposición, otro activo o un separador soltado. */
  changed(): void
  /** El activo pasa a ser `id` (un clic, un arrastre, Alt+N…). */
  activated(id: string): void
  /** Los gráficos que se aprietan ahora (comparten su columna con otro, Hd-28a). */
  squeezed(ids: ReadonlySet<string>): void
}

/** La sección Chart ya creada: lo que main.ts le pide y le manda. */
export interface ChartSection {
  readonly element: HTMLElement
  /** La fila de controles, donde main.ts pone los suyos. */
  readonly row: HTMLElement
  /** Al final de la fila, a la derecha: vacío salvo con la sección maximizada, que pone ahí la señal de
   *  los avisos, ⛶ y ⤢ (workspace.ts, PanelSpec.actions). */
  readonly actions: HTMLElement
  /** El sitio de la barra de dibujo, a la izquierda (drawing/bar.ts). */
  readonly drawBar: HTMLElement
  /** Pone los gráficos como dice `state`. */
  set(state: SectionState): void
  /** Lo que se guarda: la disposición, el orden, las partes pedidas (las de `set` o las de un
   *  separador arrastrado, no las que fuerzan los mínimos) y el activo. */
  state(): SectionState
  /** La disposición del menú de ahora. */
  layout(): ChartLayout
  /** Los gráficos, en su orden (sus puestos). */
  order(): readonly string[]
  /** El activo. */
  active(): string
  /** Hace activo a `id` (si está en la sección) y lo avisa (activated). */
  activate(id: string): void
  /** Agranda el activo dentro de la sección, ocultando los demás sin cerrarlos (MC-2 = a), o vuelve
   *  a la rejilla con sus tamaños. No se guarda. */
  toggleFocus(): void
  /** Si hay uno agrandado (Focus). */
  focused(): boolean
  /** El alto mínimo de la sección entera, con su fila (sin la pestaña de dockview). */
  minimumHeight(): number
  /** Vuelve a mirar el mínimo de cada gráfico (al poner o quitar una franja). */
  refit(): void
}

/** Crea la sección, vacía hasta el primer `set`. */
export function createChartSection(o: SectionOptions): ChartSection {
  const element = document.createElement('div')
  element.className = 'chart-section'
  const row = document.createElement('div')
  row.className = 'section-row'
  const actions = document.createElement('div')
  actions.className = 'group-actions'
  row.append(actions)
  const body = document.createElement('div')
  body.className = 'section-body'
  // La barra de dibujo: la llena drawing/bar.ts (main.ts).
  const drawBar = document.createElement('div')
  drawBar.className = 'draw-bar'
  const gridHost = document.createElement('div')
  gridHost.className = 'section-grid'
  // La barra va a la izquierda (CSS `order`) pero después de la rejilla en el orden del foco: con
  // Tab, de la fila se llega antes a la leyenda del principal, como antes de la barra.
  body.append(gridHost, drawBar)
  element.append(row, body)
  const cells = new Map<string, Cell>()
  // La clase y no createGridview: su api no trae el maximizado, que es Focus.
  const api = new GridviewComponent(gridHost, {
    orientation: Orientation.HORIZONTAL,
    proportionalLayout: true,
    createComponent: ({ id }) => {
      // Activarlo con un clic es cosa de controls.ts, con la equity (mandar activa).
      const cell = new Cell(id, o.content(id))
      cells.set(id, cell)
      return cell
    },
  })
  let state: SectionState = { layout: '1', order: [], sizes: [], active: 'price' }
  let tree: SlotTree = 0
  let squeezed = new Set<string>()
  /** Si se está arrastrando un separador de la rejilla (desde que se pulsa hasta que se suelta). */
  let dragging = false
  const showActive = () => {
    element.classList.toggle('several', state.order.length > 1)
    for (const [id, cell] of cells) cell.element.classList.toggle('active', id === state.active)
  }
  const activate = (id: string) => {
    if (id === state.active || !state.order.includes(id)) return
    state = { ...state, active: id }
    showActive()
    o.activated(id)
    o.changed()
  }
  // Al arrastrar un borde, solo cambian los gráficos que lo tocan, como entre los paneles.
  const borders = holdWhileDragged(
    gridHost,
    {
      // Es la misma rejilla con otras hojas, que también llevan su `id`.
      layout: () => api.toJSON() as unknown as SerializedDockview,
      group: (id) => cells.get(id),
    },
    0,
    () => !api.hasMaximizedGroup(),
  )
  /** El alto mínimo de un gráfico, apretado si lo está. */
  const minimumOf = (id: string) => o.minimumOf(id, squeezed.has(id))
  /** El mínimo puesto a cada celda: solo se escribe lo que cambia, porque cada escritura hace que
   *  la rejilla vuelva a repartir y avise de un cambio. */
  const given = new WeakMap<Cell, number>()
  const constrain = () => {
    for (const [id, cell] of cells) {
      const height = minimumOf(id)
      if (given.get(cell) === height) continue
      borders.release()
      given.set(cell, height)
      cell.api.setConstraints({ minimumHeight: height, minimumWidth: CHART_MIN_WIDTH })
    }
  }
  // Las partes que se guardan son las pedidas: las de `set` o las de un separador arrastrado. Las
  // que fuerzan los mínimos (una ventana baja, un gráfico con la franja Equity) no las cambian, así
  // que un espacio no se enciende con "•" sin que nadie toque nada (M7 de revisor-28); tampoco las
  // de Focus, que agranda uno sin moverlas. dockview avisa a ráfagas mientras se arrastra; main.ts
  // guarda con un momento de espera.
  gridHost.addEventListener(
    'pointerdown',
    (e) => {
      if (e.target instanceof Element && e.target.closest('.dv-sash')) dragging = true
    },
    true,
  )
  // Tras el pointerup de dockview, que pone el último tamaño.
  document.addEventListener('pointerup', () => setTimeout(() => (dragging = false)))
  api.onDidLayoutChange(() => {
    const parts = dragging ? partsOf(api.toJSON(), tree) : null
    if (parts) state = { ...state, sizes: parts }
    o.changed()
  })
  const set = (next: SectionState) => {
    const layout = layoutOrOne(next.layout)
    if (api.hasMaximizedGroup()) api.exitMaximizedGroup()
    const sizes = partsFit(next.sizes, layout) ? next.sizes : evenParts(layout)
    state = { ...next, sizes }
    tree = slotTree(layout)
    squeezed = squeezedIn(tree, state.order)
    o.squeezed(squeezed)
    borders.release()
    cells.clear()
    api.fromJSON(gridJson(tree, state.order, sizes, minimumOf))
    constrain()
    showActive()
  }
  return {
    element,
    row,
    actions,
    drawBar,
    set,
    state: () => state,
    layout: () => layoutOrOne(state.layout),
    order: () => state.order,
    active: () => state.active,
    activate,
    toggleFocus: () => {
      if (api.hasMaximizedGroup()) api.exitMaximizedGroup()
      else {
        const cell = cells.get(state.active)
        if (!cell || cells.size < 2) return
        api.maximizeGroup(cell)
      }
      o.changed()
    },
    focused: () => api.hasMaximizedGroup(),
    minimumHeight: () => {
      const focusedOn = api.hasMaximizedGroup() ? state.active : null
      return (
        SECTION_ROW + (focusedOn ? minimumOf(focusedOn) : treeMinimum(tree, state.order, minimumOf))
      )
    },
    refit: constrain,
  }
}
