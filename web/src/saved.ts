// Lo que el panel guarda en el navegador para reabrirse como se dejó: el run, la
// disposición de los paneles con sus tamaños (la de dockview), la de los gráficos dentro de la
// sección Chart (`section`, desde MC-0) y el estado de cada gráfico, con su marco. Es la
// preferencia 'panel' de prefs.ts (cayiforge:panel:v1). Lo que no se pueda leer se ignora y el
// panel arranca de fábrica, sin errores.
//
// Va también, sin el run, en los espacios de trabajo, que se guardan para siempre en el disco
// (workspaces.ts): **solo cambia añadiendo campos**, opcionales, como `folded`. Si de verdad hay
// que cambiar su forma, no basta con subir la versión, que dejaría inservibles los espacios
// guardados: se escribe un migrate() que convierta lo viejo, como withSection con lo de antes de
// MC-0. Los congelados en web/test/fixtures/ lo vigilan (frozen-workspaces.test.mjs).

import type { SerializedDockview } from 'dockview-core'
import { MIN_LOWER_PANE } from './charts/panes'
import { columnsOf, evenParts, layoutById, layoutOf, partsFit } from './multichart'
import { type Pref, pref } from './prefs'
import { TIMEFRAMES, type Timeframe } from './timeframes'

/** Los paneles fijos (main.ts), por su id, que es también su componente de dockview, en el orden
 *  en que se abren; los gráficos añadidos de antes de MC-0, con el componente CHART_COMPONENT (hoy
 *  van dentro de la sección, `Saved.section`, y withSection los saca de ahí). La disposición
 *  guardada (`layout`) los nombra: renombrar o quitar uno la deja ilegible, también en los
 *  espacios guardados (frozen-workspaces.test.mjs lo vigila). */
export const PANEL_IDS = ['price', 'equity', 'run', 'trials', 'trades'] as const
export type PanelId = (typeof PANEL_IDS)[number]
export const CHART_COMPONENT = 'chart'

/** Los paneles fijos sin botón en la barra, que salen como pestaña detrás de otro (su `of`) para
 *  que se vean aunque no estén delante: todo panel tiene su pestaña a la vista y el atajo es
 *  además. Con su título, el de su pestaña, porque withNewPanels la escribe en
 *  una disposición guardada. */
export const TABS_BEHIND = {
  trials: { of: 'run', title: 'Trials' },
  trades: { of: 'equity', title: 'Trades' },
} as const satisfies Partial<Record<PanelId, { of: PanelId; title: string }>>

/** Los paneles fijos que conoce una disposición guardada sin `known` (de antes de que existiera):
 *  los que tienen botón. Trials y Trades, sin botón, solo se veían si se abrían con su atajo, así
 *  que una de antes sin ellos no dice que se cerraran: vuelven a salir, también si se cerraron. */
export const LEGACY_KNOWN: readonly PanelId[] = ['price', 'equity', 'run']

/** El estado de un gráfico de precio: su marco, sus interruptores ✛ y 🔗, su escala (LOG, AUTO),
 *  lo elegido para su leyenda y la altura de sus franjas. */
export interface ChartState {
  /** 'bar' solo en lo guardado antes de Hd-19, cuando un gráfico sin marco propio seguía el de la
   *  barra: se lee como el de entonces, `Saved.tf` (withOwnTfs). */
  tf: Timeframe | 'bar'
  cross: boolean
  link: boolean
  log: boolean
  auto: boolean
  /** Lo que ella eligió para su leyenda: abierta o recogida. Sin él, se decide
   *  sola según su alto y lo que taparía (legendshell.ts); lo automático no se guarda. Opcional: obligatorio,
   *  isChart rechazaría lo guardado antes y se perdería la disposición. */
  legend?: 'open' | 'collapsed'
  /** De antes de `legend`: si tenía plegadas las filas de los indicadores (˅). Plegadas, se reabre
   *  recogida; false no dice nada: lo escribía siempre (legendChoice). Se sigue escribiendo a true con
   *  `legend: 'collapsed'`, para un panel de antes: sin él la abriría desplegada (keptLegend). */
  folded?: boolean
  /** La altura en píxeles de la franja del volumen, la del %B y la de la equity, si la persona las
   *  cambió. Opcional, como `folded`: sin ella, o sin una, la de
   *  fábrica. */
  heights?: PaneHeights
  /** El marco que enseñaba al guardarlo, solo si no era el suyo (`tf`), que no cabía en el run
   *  (Hd-19c, corrector-28). Es el de la URL (`charts=`): con él, recargar reconoce lo guardado.
   *  Depende del run: el "•" de los espacios no lo cuenta. Opcional, como `folded`. */
  shown?: Timeframe
  /** Si lleva la franja de la equity. Opcional, como `folded`: sin
   *  ella, no la lleva. */
  equity?: boolean
}

/** La altura en píxeles de las franjas de un gráfico de precio, por su indicador (y la de la
 *  equity, MC-1 = c). */
export interface PaneHeights {
  volume?: number
  percentB?: number
  equity?: number
}

/** La escala de la equity: LOG y AUTO. */
export interface ScaleState {
  log: boolean
  auto: boolean
}

/** Todo lo guardado. */
export interface Saved {
  run: string
  /** El marco del principal, que repite el suyo en `charts`. Antes de Hd-19, el de la barra, que
   *  da el de los gráficos guardados con 'bar' (withOwnTfs). Sigue escribiéndose: lo guardado solo
   *  cambia añadiendo campos, y sin él un panel de antes no lo leería. */
  tf: Timeframe
  layout: SerializedDockview
  /** Por id de gráfico: 'price', 'price-2'… */
  charts: Record<string, ChartState>
  equity: ScaleState
  /** Los paneles fijos que existían al guardarlo (PANEL_IDS de entonces): uno de ellos que no esté
   *  en `layout` lo cerró la persona; uno que no, es nuevo, y withNewPanels lo añade. Opcional: lo
   *  guardado antes no lo trae (LEGACY_KNOWN). */
  known?: string[]
  /** Si Run · Trials, sola en su columna, está desplegada entera (Hd-22, workspace.ts). Opcional,
   *  como `folded`: lo guardado antes no lo trae, y sin él se abre plegada. */
  runUnfolded?: boolean
  /** Los gráficos dentro de la sección Chart: su disposición, su orden y
   *  sus partes. Sin ella (lo guardado antes, con los gráficos como paneles de dockview),
   *  withSection la saca de `layout`. */
  section?: SectionState
  /** Lock all drawings y Hide all drawings (barra-diseno.md §1): del espacio de trabajo, así que
   *  cuentan para su "•". Solo se escriben encendidos: lo guardado antes, sin ellos, es apagado. */
  drawingsLocked?: boolean
  drawingsHidden?: boolean
}

/** Los gráficos de la sección Chart (chartsection.ts): la disposición del menú Multi Chart
 *  (`layout`, su id), qué gráfico va en cada puesto (`order`, por su id: el principal, 'price', el
 *  primero), las partes de cada rama de la rejilla (`sizes`, en preorden: evenParts; partes y no
 *  píxeles, para que otra ventana no cuente) y el activo, el que manda la fila (`active`). Formato
 *  propio, no el de dockview: el suyo ha cambiado dentro de la v8. */
export interface SectionState {
  layout: string
  order: string[]
  sizes: number[][]
  active: string
}

/** Lo elegido para la leyenda del gráfico guardado `state`; null, nada (va sola). Lo de antes de
 *  `legend` con los indicadores plegados, recogida. */
export const legendChoice = (
  state: Pick<ChartState, 'legend' | 'folded'>,
): 'open' | 'collapsed' | null => state.legend ?? (state.folded ? 'collapsed' : null)

/** Lo que se guarda de lo elegido para una leyenda (legendChoice lo lee); nada, si va sola. */
export const keptLegend = (
  choice: 'open' | 'collapsed' | null,
): Pick<ChartState, 'legend' | 'folded'> =>
  choice === null ? {} : { legend: choice, ...(choice === 'collapsed' && { folded: true }) }

/** El id de un gráfico de precio: 'price', el principal, o 'price-N'. */
export const isChartId = (id: unknown): id is string =>
  typeof id === 'string' && /^price(-[2-9])?$/.test(id)

/** Si `v` es una sección que se puede poner: una disposición del menú, tantos gráficos como pide,
 *  distintos y con el principal el primero, unas partes que le valen y el activo entre ellos. */
export function isSection(v: unknown): v is SectionState {
  if (!isObject(v)) return false
  const layout = layoutById(v.layout)
  const { order } = v
  return (
    layout !== undefined &&
    Array.isArray(order) &&
    order.length === layout.count &&
    order.every(isChartId) &&
    new Set(order).size === order.length &&
    order[0] === 'price' &&
    partsFit(v.sizes, layout) &&
    typeof v.active === 'string' &&
    order.includes(v.active)
  )
}

const isTf = (v: unknown): v is Timeframe => TIMEFRAMES.includes(v as Timeframe)
const isObject = (v: unknown): v is Record<string, unknown> =>
  typeof v === 'object' && v !== null && !Array.isArray(v)
const isScale = (v: unknown): v is ScaleState =>
  isObject(v) && typeof v.log === 'boolean' && typeof v.auto === 'boolean'
const isChart = (v: unknown): v is ChartState =>
  isObject(v) &&
  isScale(v) &&
  (isTf(v.tf) || v.tf === 'bar') &&
  typeof v.cross === 'boolean' &&
  typeof v.link === 'boolean' &&
  (v.folded === undefined || typeof v.folded === 'boolean') &&
  (v.legend === undefined || v.legend === 'open' || v.legend === 'collapsed') &&
  (v.heights === undefined || isHeights(v.heights)) &&
  (v.shown === undefined || isTf(v.shown)) &&
  (v.equity === undefined || typeof v.equity === 'boolean')

/** El estado de un gráfico con su marco, sin el 'bar' de antes de Hd-19. */
export type OwnChartState = ChartState & { tf: Timeframe }

/** Los estados de los gráficos de `state`, cada uno con su marco: un 'bar' (guardado antes de
 *  Hd-19, cuando el gráfico seguía la barra) pasa a ser el marco de la barra de entonces,
 *  `state.tf`. Así lo de antes se reabre como se veía. */
export function withOwnTfs(state: Pick<Saved, 'tf' | 'charts'>): Record<string, OwnChartState> {
  return Object.fromEntries(
    Object.entries(state.charts).map(([id, chart]) => [
      id,
      { ...chart, tf: chart.tf === 'bar' ? state.tf : chart.tf },
    ]),
  )
}

/** Lo más alta que puede venir una franja guardada, en píxeles: más que cualquier pantalla. */
const MAX_PANE_HEIGHT = 2000

/** Unas alturas que se pueden usar: solo las de las tres franjas, en píxeles enteros, entre lo
 *  menos que deja la librería al arrastrar y MAX_PANE_HEIGHT. */
const isHeights = (v: unknown): v is PaneHeights =>
  isObject(v) &&
  Object.entries(v).every(
    ([k, h]) =>
      (k === 'volume' || k === 'percentB' || k === 'equity') &&
      Number.isInteger(h) &&
      (h as number) >= MIN_LOWER_PANE &&
      (h as number) <= MAX_PANE_HEIGHT,
  )

/** Si `v` es algo guardado que se puede reabrir (la disposición, solo por encima). */
export const isSaved = (v: unknown): v is Saved =>
  isObject(v) &&
  typeof v.run === 'string' &&
  isTf(v.tf) &&
  isObject(v.layout) &&
  isObject(v.charts) &&
  Object.values(v.charts).every(isChart) &&
  isScale(v.equity) &&
  (v.known === undefined ||
    (Array.isArray(v.known) && v.known.every((id) => typeof id === 'string'))) &&
  (v.runUnfolded === undefined || typeof v.runUnfolded === 'boolean') &&
  (v.section === undefined || isSection(v.section)) &&
  (v.drawingsLocked === undefined || typeof v.drawingsLocked === 'boolean') &&
  (v.drawingsHidden === undefined || typeof v.drawingsHidden === 'boolean')

/** La disposición de `state` con los paneles de TABS_BEHIND que no conocía (no están en su
 *  `known`), cada uno como pestaña detrás de la de su `of`, como en la de fábrica: así una
 *  disposición de antes de un panel lo enseña sin tener que conocer su atajo, y uno que la persona
 *  cerró sigue cerrado. Si su `of` no está abierto, no se añade (sale con su atajo). Lo que no
 *  tenga la forma de dockview se devuelve tal cual: lo rechaza workspace.restore. Es pura, para
 *  que el "•" de los espacios (sameWorkspace) compare con lo mismo que se abre. */
export function withNewPanels(state: Pick<Saved, 'layout' | 'known'>): SerializedDockview {
  const { layout } = state
  // Sin comprobar antes en sameWorkspace: un espacio importado puede traer cualquier cosa.
  const known: readonly unknown[] = Array.isArray(state.known) ? state.known : LEGACY_KNOWN
  const panels: unknown = layout.panels
  if (!isObject(panels)) return layout
  const missing = Object.entries(TABS_BEHIND).filter(
    ([id]) => !known.includes(id) && !(id in panels),
  )
  if (missing.length === 0) return layout
  const grid: unknown = layout.grid
  if (!isObject(grid)) return layout
  const added: Record<string, unknown> = {}
  const root = addBehind(grid.root, (views) => {
    const extra = missing.filter(([, { of }]) => views.includes(of)).map(([id]) => id)
    for (const id of extra) {
      const { title } = TABS_BEHIND[id as keyof typeof TABS_BEHIND]
      added[id] = { id, contentComponent: id, tabComponent: 'help', title }
    }
    return extra
  })
  if (Object.keys(added).length === 0) return layout
  return {
    ...layout,
    grid: { ...layout.grid, root: root as SerializedDockview['grid']['root'] },
    panels: { ...panels, ...added } as SerializedDockview['panels'],
  }
}

/** El nodo `node` de la rejilla con, en cada grupo, las pestañas que diga `extra` (de sus `views`)
 *  añadidas al final y sin cambiar la activa. */
function addBehind(node: unknown, extra: (views: string[]) => string[]): unknown {
  if (!isObject(node)) return node
  const { data } = node
  if (node.type === 'branch' && Array.isArray(data))
    return { ...node, data: data.map((child) => addBehind(child, extra)) }
  if (node.type !== 'leaf' || !isObject(data) || !Array.isArray(data.views)) return node
  const more = extra(data.views.filter((v): v is string => typeof v === 'string'))
  return more.length ? { ...node, data: { ...data, views: [...data.views, ...more] } } : node
}

type GridNode = SerializedDockview['grid']['root']

/** Lo guardado (`state`) con sus gráficos en la sección Chart (MC-0): si ya la trae, tal cual; si
 *  no (lo de antes, con cada gráfico como un panel de dockview), su `section` sale de esos paneles
 *  y se quitan de `layout`. Su disposición es la del menú que tenían (layoutOf) o, si se habían
 *  arrastrado a otra forma, en columnas; el orden, el principal y los demás por su número; las
 *  partes, iguales; el activo, el del grupo activo si era un gráfico. El sitio de un grupo que se
 *  quita pasa al de su rama que lleva el principal (o al de antes): Run · Trials conserva su ancho
 *  y lo de debajo (la equity arrastrada), su alto. Si el principal estaba cerrado con otros
 *  abiertos, la sección, con él, va al sitio del de número más bajo. Es pura (no toca lo que lee):
 *  el "•" de los espacios compara con lo mismo que se abre. Lo que no tenga la forma de dockview,
 *  tal cual (lo rechaza workspace.restore). */
export function withSection<T extends Pick<Saved, 'layout' | 'section'>>(state: T): T {
  if (state.section !== undefined) return state
  const { layout } = state
  const panels: unknown = layout?.panels
  const grid: unknown = layout?.grid
  if (!isObject(panels) || !isObject(grid) || !isObject(grid.root)) return state
  const gridRoot = grid.root as unknown as GridNode
  const isAdded = (id: string) =>
    isObject(panels[id]) &&
    (panels[id] as { contentComponent?: unknown }).contentComponent === CHART_COMPONENT
  const added = Object.keys(panels)
    .filter((id) => isAdded(id) && isChartId(id))
    .sort((a, b) => chartNumber(a) - chartNumber(b))
  const order = ['price', ...added]
  const isChart = (id: string) => id === 'price' || isAdded(id)
  let shape = columnsOf(order.length)
  try {
    const found = layoutOf(layout, isChart)
    if (found?.count === order.length) shape = found
  } catch {
    // Una rejilla rota: en columnas, y la rechazará workspace.restore.
  }
  const activeView = activeViewOf(gridRoot, layout.activeGroup)
  const section: SectionState = {
    layout: shape.id,
    order,
    sizes: evenParts(shape),
    active: activeView && order.includes(activeView) ? activeView : 'price',
  }
  if (added.length === 0 || !Array.isArray(grid.root.data)) return { ...state, section }
  // Con el principal cerrado y otros abiertos (el modelo de antes lo dejaba), la sección ocupa el
  // sitio del de número más bajo, que pasa a ser el del principal: no se queda sin grupo.
  const mainClosed = groupWith(gridRoot, 'price') === undefined
  const start = mainClosed ? renamedView(gridRoot, added[0], 'price') : gridRoot
  const kids = withoutIn(start.data as GridNode[], new Set(mainClosed ? added.slice(1) : added))
  if (kids.length === 0) return state
  // Una raíz con una sola rama dentro pasa a ser esa rama, que va en el otro sentido. La de la raíz
  // es la otra medida: la de la rama que sube, que es la suya.
  const [only] = kids
  const flip = kids.length === 1 && only.type === 'branch'
  const root = flip ? only : ({ ...gridRoot, data: kids } as GridNode)
  const orientation = (
    flip
      ? layout.grid.orientation === 'HORIZONTAL'
        ? 'VERTICAL'
        : 'HORIZONTAL'
      : layout.grid.orientation
  ) as SerializedDockview['grid']['orientation']
  const kept = Object.fromEntries(Object.entries(panels).filter(([id]) => !added.includes(id)))
  if (mainClosed)
    kept.price = { id: 'price', contentComponent: 'price', tabComponent: 'help', title: 'Chart' }
  // El grupo activo, si se fue, el del principal.
  const groups = groupIds(root)
  const activeGroup = groups.includes(layout.activeGroup ?? '')
    ? layout.activeGroup
    : groupWith(root, 'price')
  return {
    ...state,
    layout: {
      ...layout,
      activeGroup,
      grid: { ...layout.grid, root, orientation },
      panels: kept as SerializedDockview['panels'],
    },
    section,
  }
}

/** El número de un gráfico: 1 el principal, N en 'price-N'. */
const chartNumber = (id: string) => Number(id.split('-')[1] ?? 1)

/** La pestaña delante del grupo `group` de la rejilla `node`, o undefined. */
function activeViewOf(node: GridNode, group: string | undefined): string | undefined {
  if (node.type === 'leaf') {
    const data = node.data as { id?: string; activeView?: string }
    return data.id === group ? data.activeView : undefined
  }
  for (const kid of node.data as GridNode[]) {
    const found = activeViewOf(kid, group)
    if (found) return found
  }
  return undefined
}

/** Lo que queda en su rama del nodo `node` sin las pestañas `gone`, para ponerlo en su lugar: nada
 *  si se queda sin ninguna; un grupo, si lo es o si es lo único que queda de una rama; y si de una
 *  rama solo queda otra rama, sus hijos, que van en el sentido de la de arriba. El sitio de lo que
 *  se quita pasa al hermano que lleva el principal o, sin él, al de antes (o al siguiente). */
function withoutViews(node: GridNode, gone: ReadonlySet<string>): GridNode[] {
  if (node.type === 'leaf') {
    const data = node.data as { views: string[]; activeView?: string }
    const views = data.views.filter((v) => !gone.has(v))
    if (views.length === 0) return []
    if (views.length === data.views.length) return [node]
    const activeView = views.includes(data.activeView ?? '') ? data.activeView : views[0]
    return [{ ...node, data: { ...data, views, activeView } } as GridNode]
  }
  const kids = withoutIn(node.data as GridNode[], gone)
  if (kids.length === 0) return []
  if (kids.length > 1) return [{ ...node, data: kids } as GridNode]
  const [only] = kids
  return only.type === 'leaf' ? [{ ...only, size: node.size }] : (only.data as GridNode[])
}

/** Los hijos `before` de una rama sin las pestañas `gone` (withoutViews), con el sitio que dejan
 *  los que se van dado a un hermano. */
function withoutIn(before: readonly GridNode[], gone: ReadonlySet<string>): GridNode[] {
  const kept = before.map((kid) => withoutViews(kid, gone))
  const kids = kept.flat()
  const main = kids.findIndex((k) => holds(k, 'price'))
  for (const [i, k] of kept.entries()) {
    if (k.length > 0) continue
    // A quién: al del principal; si no, al último de los de antes que quedan, o al primero.
    const earlier = kept.slice(0, i).flat().length
    const to = main >= 0 ? main : Math.max(0, earlier - 1)
    if (kids[to]) kids[to] = { ...kids[to], size: (kids[to].size ?? 0) + (before[i].size ?? 0) }
  }
  return kids
}

/** El nodo `node` con la pestaña `from` cambiada por `to` en su grupo (y delante, si lo estaba). */
function renamedView(node: GridNode, from: string, to: string): GridNode {
  if (node.type === 'branch')
    return { ...node, data: (node.data as GridNode[]).map((k) => renamedView(k, from, to)) }
  const data = node.data as { views: string[]; activeView?: string }
  if (!data.views.includes(from)) return node
  const views = data.views.map((v) => (v === from ? to : v))
  const activeView = data.activeView === from ? to : data.activeView
  return { ...node, data: { ...data, views, activeView } } as GridNode
}

/** Los ids de los grupos de `node`. */
const groupIds = (node: GridNode): string[] =>
  node.type === 'leaf'
    ? [(node.data as { id: string }).id]
    : (node.data as GridNode[]).flatMap(groupIds)

/** El id del grupo de `node` con la pestaña `view`, o undefined. */
function groupWith(node: GridNode, view: string): string | undefined {
  if (node.type === 'leaf') {
    const data = node.data as { id: string; views: string[] }
    return data.views.includes(view) ? data.id : undefined
  }
  for (const kid of node.data as GridNode[]) {
    const found = groupWith(kid, view)
    if (found) return found
  }
  return undefined
}

/** Si en `node` hay un grupo con la pestaña `view`. */
function holds(node: GridNode, view: string): boolean {
  return node.type === 'leaf'
    ? (node.data as { views: string[] }).views.includes(view)
    : (node.data as GridNode[]).some((kid) => holds(kid, view))
}

/** La clave de antes de prefs.ts: lo que haya se pasa una vez a la de ahora y se borra. */
const OLD_KEY = 'cayiforge.panel.v1'

let stored: Pref<Saved | null> | null = null

/** La preferencia 'panel', creada la primera vez que se pide (y con ella, la migración). */
function panelPref(): Pref<Saved | null> {
  if (stored) return stored
  const made = pref<Saved | null>('panel', null, { accept: (v) => (isSaved(v) ? v : undefined) })
  try {
    const old = localStorage.getItem(OLD_KEY)
    if (old !== null) {
      localStorage.removeItem(OLD_KEY)
      const v: unknown = JSON.parse(old)
      if (made.get() === null && isSaved(v)) made.set(v)
    }
  } catch {
    // JSON roto o localStorage no disponible: no hay nada que pasar.
  }
  stored = made
  return made
}

/** Lo guardado, o null si no hay o no se puede leer. La disposición solo se comprueba por
 *  encima: la valida workspace.restore. */
export const loadSaved = (): Saved | null => panelPref().get()

/** Guarda `state` en lugar de lo que hubiera; si no se puede, sigue sin avisar. */
export const save = (state: Saved) => panelPref().set(state)

/** Borra lo guardado: la próxima vez, el panel arranca de fábrica. */
export const forgetSaved = () => panelPref().reset()
