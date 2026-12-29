// El alto de la zona de los paneles, con el pliegue: la primera pantalla
// es el header, la fila del run y la fila de arriba llenando justo el alto que queda; lo que se
// arrastre debajo (la equity, en un espacio guardado así), con su alto en píxeles (Hd-8), y se
// llega bajando la página, como en Binance. De fábrica no hay nada debajo (Hd-29). Cada panel tiene
// además su alto mínimo (MIN_HEIGHT), que manda sobre el pliegue: en una ventana más baja, la
// página baja en vez de apretarlo. Aquí, las cuentas, sin dockview, para las pruebas
// (pageheight.test.mjs); quien las aplica, y cuándo, workspace.ts.

import type { SerializedDockview } from 'dockview-core'
import {
  CANDLES_PANE,
  LOWER_PANE_HEIGHT,
  SQUEEZED_CANDLES_PANE,
  SQUEEZED_LOWER_PANE,
} from './charts/panes'
import { CHART_COMPONENT, type PanelId } from './saved'

/** El hueco entre dos grupos, y entre los grupos y el borde de la ventana, en px (`--dock-gap`, en
 *  style.css). Entre grupos lo pone dockview (`theme.gap`); el de los bordes, el relleno de `.dock`. */
export const DOCK_GAP = 4

/** El alto de la barra de pestañas de un grupo de dockview: el aire, el chip y su margen de arriba y
 *  de abajo (`--air`, `--chip` y `--chip-margin`, en style.css). */
export const TAB_BAR = 36

/** Lo que ocupa en cada gráfico de la sección Chart lo que no son velas ni paneles de indicadores,
 *  medido (Hd-20): su eje de tiempo (28). Sus marcos y LOG/AUTO van en la fila de la sección
 *  (MC-3), que va una vez, con la pestaña (SECTION_CHROME). */
export const PRICE_CHROME = 28

/** El alto de la fila de controles de la sección Chart (medido en style.css, `.section-row`). */
export const SECTION_ROW = 32

/** Lo que ocupa la sección Chart una sola vez, sea cual sea su número de gráficos: la pestaña y la
 *  fila de controles (SECTION_ROW, chartsection.ts). */
export const SECTION_CHROME = TAB_BAR + SECTION_ROW

/** Lo menos que miden las velas de un Chart (Hd-20): lo que les quedaba con el mínimo de antes (460)
 *  y lo de fábrica (Volume y %B, de 90), 192 px, más 1 que la librería deja sin usar (reparte un
 *  alto par: `panesHeight`, timechart.ts). Deja sitio a la leyenda, que va encima (unos 160 px), y
 *  a unas filas de velas debajo; más del triple del suelo de la librería al repartir
 *  (MIN_MAIN_PANE). */
export const CANDLES_MIN = CANDLES_PANE + 1

/** El alto mínimo de un gráfico de la sección Chart con paneles de indicadores de alto `lower` (px;
 *  de fábrica, 90 cada uno): velas, cada panel con su separador de 1 px y el eje, sin la pestaña ni
 *  la fila de la sección (SECTION_CHROME), donde van sus marcos y LOG/AUTO (MC-3). Así entero cabe
 *  en el pliegue o, si la ventana no llega, manda él y la página baja (Hd-20). */
export function priceMinimum(lower: readonly number[]): number {
  return PRICE_CHROME + CANDLES_MIN + lower.reduce((total, h) => total + h + 1, 0)
}

/** Lo menos que miden las velas de un Chart apretado, más el 1 que
 *  la librería deja sin usar, como en CANDLES_MIN. */
export const SQUEEZED_CANDLES = SQUEEZED_CANDLES_PANE + 1

/** El suelo de un gráfico que comparte su columna de la sección, a lo alto, con otro (Hd-28a = c):
 *  lo fijo (PRICE_CHROME), las velas en SQUEEZED_CANDLES y cada panel de indicador en
 *  SQUEEZED_LOWER_PANE (o el suyo, si es menos), con su separador. Por debajo de él, la página
 *  baja. Cómo se aprieta hasta ahí, fitPaneHeights (charts/panes.ts). */
export function squeezedMinimum(lower: readonly number[]): number {
  return (
    PRICE_CHROME +
    SQUEEZED_CANDLES +
    lower.reduce((total, h) => total + Math.min(h, SQUEEZED_LOWER_PANE) + 1, 0)
  )
}

/** El alto mínimo de cada panel, con su barra de pestañas, en píxeles: por su contenido (`id` del
 *  fijo). Un grupo con varios lleva el mayor de todos, también de los que están detrás: cambiar de
 *  pestaña no cambia el alto de la página. La sección Chart, con un gráfico con lo de fábrica (su
 *  volumen y su %B de 90 px), mientras no diga el suyo (`Minimum`); la equity, con su distancia a
 *  la liquidación. */
export const MIN_HEIGHT: Readonly<Record<PanelId, number>> = {
  price: SECTION_CHROME + priceMinimum([LOWER_PANE_HEIGHT, LOWER_PANE_HEIGHT]),
  equity: 240,
  run: 240,
  trials: 300,
  trades: 240,
}

/** El alto mínimo del panel `id` de contenido `component`. */
export type Minimum = (id: string, component: string | undefined) => number

/** El de MIN_HEIGHT, por su contenido; 0 si no tiene. */
export const byContent: Minimum = (_, component) =>
  MIN_HEIGHT[component as keyof typeof MIN_HEIGHT] ?? 0

/** El alto mínimo de un grupo con los paneles `panels`: el mayor de `minimum`; 0 si ninguno tiene. */
export function groupMinimum(
  panels: readonly { id: string; component: string | undefined }[],
  minimum: Minimum = byContent,
): number {
  return Math.max(0, ...panels.map(({ id, component }) => minimum(id, component)))
}

export type GridNode = SerializedDockview['grid']['root']
export const isLeaf = (node: GridNode) => node.type === 'leaf'
export const childrenOf = (node: GridNode) => node.data as GridNode[]

/** El id del primer grupo de `node` (él mismo, si es un grupo). */
function firstGroup(node: GridNode): string {
  return isLeaf(node) ? (node.data as { id: string }).id : firstGroup(childrenOf(node)[0])
}

/** Los grupos de `node`, en su orden y con sus ramas: los de una columna dicen dónde está cada
 *  uno, sin sus tamaños. */
function columnKey(node: GridNode): string {
  return isLeaf(node) ? firstGroup(node) : `(${childrenOf(node).map(columnKey).join(' ')})`
}

const sum = (values: number[]) => values.reduce((total, value) => total + value, 0)

/** Lo que ocupan los huecos entre `n` grupos (o ramas) seguidos, con `gap` px entre dos. */
const gapsIn = (n: number, gap: number) => gap * Math.max(0, n - 1)

/** El alto mínimo de un nodo de la disposición `layout`: un grupo, el de sus paneles (`minimum`);
 *  una rama que apila sus hijos (`stacks`), la suma de los suyos con sus huecos (`gap`); una que los
 *  pone uno al lado de otro, el mayor. */
function nodeMinimum(
  layout: SerializedDockview,
  node: GridNode,
  stacks: boolean,
  minimum: Minimum,
  gap: number,
): number {
  if (isLeaf(node)) {
    const { views } = node.data as { views: string[] }
    const panels = views.map((id) => ({ id, component: layout.panels[id]?.contentComponent }))
    return groupMinimum(panels, minimum)
  }
  const minimums = childrenOf(node).map((child) =>
    nodeMinimum(layout, child, !stacks, minimum, gap),
  )
  return stacks ? sum(minimums) + gapsIn(minimums.length, gap) : Math.max(0, ...minimums)
}

/** La fila de una columna, por su primer grupo, y su alto. */
export interface GroupHeight {
  group: string
  height: number
}

/** Un grupo que acaba antes del fondo de la zona: dockview lo mide hasta el fondo, y debajo de lo
 *  que se ve de él quedan `background` px de fondo de página. `column`, los grupos de la columna en
 *  que estaba (`columnKey`): movido a otra, ese fondo ya no es suyo (withoutBackground). */
export interface Ended {
  group: string
  background: number
  column: string
}

/** Una disposición con el pliegue puesto: el alto de la zona (`height`), la disposición con sus
 *  tamaños ya en ese alto (`layout`), los grupos que acaban antes del fondo de la zona (`ended`) y la
 *  fila de arriba de cada columna que apila, por su primer grupo, con el alto que le da el pliegue
 *  (`tops`: el pliegue o su mínimo, también si se le dejó el que tenía). */
export interface Folded {
  height: number
  layout: SerializedDockview
  ended: Ended[]
  tops: GroupHeight[]
}

/** `px`, en px enteros, hacia abajo: con zoom o una pantalla a escala, la ventana y lo de encima miden
 *  fracciones, y redondear hacia arriba dejaba la página con 1 px de scroll y su barra. La holgura, por
 *  lo que Chromium redondea al medir (676,99). */
export const wholePx = (px: number): number => Math.floor(px + 0.02)

/** El pliegue `fold`, en px enteros, o `minimum` si es más: nadie baja de su mínimo por llegar
 *  justo al pliegue. Es lo que mide la fila de arriba, un grupo que acaba en el pliegue y uno
 *  maximizado. */
const foldOrMinimum = (fold: number, minimum: number) => Math.max(wholePx(fold), minimum)

/** Cuánto se ve, con su pestaña, de un grupo solo en su columna que acaba antes del fondo de la
 *  zona, en el pliegue `fold` y con su mínimo `minimum`. */
export type Seen = (fold: number, minimum: number) => number

/** Hasta el pliegue o, si no cabe, su mínimo (Hd-20). Para un Run · Trials desplegado, su mínimo es
 *  su contenido (workspace.ts): lo que mide entero. */
export const toFold: Seen = (fold, minimum) => foldOrMinimum(fold, minimum)

/** Lo que se ve de Run · Trials plegado:
 *  hoy, lo que cabe hasta el pliegue, como un Chart. Va aparte del estado y del botón
 *  (workspace.ts): una "vista general" que eligiera qué se ve de Run de primeras
 *  cambiaría solo esto. */
export const runFolded: Seen = toFold

/** Si un grupo solo en su columna, con paneles de contenido `components`, acaba antes del fondo de
 *  la zona y cuánto se ve de él (`foldLayout`), o null si mide la zona entera. Debajo, fondo de
 *  página. */
export type Ends = (components: readonly (string | undefined)[]) => Seen | null

/** Si un panel de contenido `component` es la sección Chart. Uno de antes de MC-0, con un gráfico
 *  como panel (CHART_COMPONENT), también, por si llega sin convertir. */
export const isChart = (component: string | undefined) =>
  component === 'price' || component === CHART_COMPONENT

/** Si entre `components` está la sección Chart. */
const hasPrice = (components: readonly (string | undefined)[]) => components.some(isChart)

/** Los paneles de contenido que se pliegan y se despliegan con su grupo (Hd-22). */
export const FOLDING: ReadonlySet<string | undefined> = new Set(['run', 'trials'])

/** Qué grupos acaban antes del fondo de la zona cuando están solos en su columna: uno con un Chart,
 *  en el pliegue (carril-perfil con el criterio de Cayi, 2026-12-05: se sigue de Hd-20, "Price
 *  entero cabe en el pliegue"); y Run · Trials (Hd-22), plegado (`runFolded`) o, desplegado
 *  (`unfolded`), en su contenido. Los demás miden la zona. */
export const endsAlone =
  (unfolded: boolean): Ends =>
  (components) => {
    if (hasPrice(components)) return toFold
    if (components.some((c) => FOLDING.has(c))) return unfolded ? toFold : runFolded
    return null
  }

/** Reparte `total` px entre partes con pesos `weights` (sus tamaños de ahora) y mínimos `minimums`:
 *  en proporción a los pesos, y la que no llegue a su mínimo, en él, repartiendo lo demás entre las
 *  otras. En enteros, el resto a la última. Si los mínimos suman más que `total`, cada una en el
 *  suyo. Sin pesos (todos 0), a partes iguales. */
export function share(
  total: number,
  weights: readonly number[],
  minimums: readonly number[],
): number[] {
  const n = weights.length
  const w = weights.every((x) => x <= 0) ? weights.map(() => 1) : weights.map((x) => Math.max(0, x))
  const fixed = new Array<boolean>(n).fill(false)
  let sizes = minimums.slice()
  for (;;) {
    const left = total - sum(minimums.filter((_, i) => fixed[i]))
    const weight = sum(w.filter((_, i) => !fixed[i]))
    sizes = w.map((x, i) => (fixed[i] ? minimums[i] : weight > 0 ? (left * x) / weight : 0))
    const short = sizes.findIndex((size, i) => !fixed[i] && size < minimums[i])
    if (short < 0) break
    fixed[short] = true
  }
  const whole = sizes.map(Math.floor)
  whole[n - 1] += Math.max(0, total - sum(whole))
  return whole.map((size, i) => Math.max(size, minimums[i]))
}

/** Las columnas de la disposición `layout` (la raíz, si apila sus hijos, o cada hija de la raíz,
 *  si los pone uno al lado de otro), si una apila (`stacks`), si tiene algo debajo de su primer
 *  hijo (`split`) y si es un grupo solo (`alone`). */
function columnsOf(layout: SerializedDockview) {
  const { root } = layout.grid
  const rootStacks = layout.grid.orientation === 'VERTICAL'
  const columns = rootStacks || isLeaf(root) ? [root] : childrenOf(root)
  // Las ramas alternan: si la raíz apila, sus hijas no, y al revés.
  const stacks = (column: GridNode) => (column === root) === rootStacks
  // Solo una columna que apila varios tiene algo debajo; si no, toda ella es fila de arriba.
  const split = (column: GridNode) =>
    !isLeaf(column) && stacks(column) && childrenOf(column).length > 1
  // Una hija de la raíz que pone sus hijas una al lado de otra, y que es un grupo.
  const alone = (column: GridNode) => columns[0] !== root && isLeaf(column)
  return { root, columns, stacks, split, alone }
}

/** Qué paneles tiene cada columna de la disposición `layout` y cómo van en ella, por su primer grupo; el
 *  orden de las pestañas de un grupo no cuenta, ni si dockview le cambió el nombre al moverlo. */
export function columnShapes(layout: SerializedDockview): Map<string, string> {
  const shape = (node: GridNode): string =>
    isLeaf(node) ? viewsKey(node) : `(${childrenOf(node).map(shape).join(' ')})`
  return new Map(columnsOf(layout).columns.map((column) => [firstGroup(column), shape(column)]))
}

/** Los grupos solos en su columna de la disposición `layout`: los que `Ends` puede hacer acabar
 *  antes del fondo de la zona. */
export function aloneInColumn(layout: SerializedDockview): string[] {
  const { columns, alone } = columnsOf(layout)
  return columns.filter(alone).map(firstGroup)
}

/** Si en la disposición `layout` hay un grupo de Run · Trials solo en su columna: el único que se
 *  pliega y se despliega (Hd-22). */
export function foldsAlone(layout: SerializedDockview): boolean {
  const { columns, alone } = columnsOf(layout)
  return columns
    .filter(alone)
    .some((column) =>
      (column.data as { views: string[] }).views.some((id) =>
        FOLDING.has(layout.panels[id]?.contentComponent),
      ),
    )
}

/** Los grupos del borde de abajo de `node`: él, si es un grupo; si apila sus hijos (`stacks`), los
 *  del último; si no, los de cada uno. */
function bottomGroups(node: GridNode, stacks: boolean): string[] {
  if (isLeaf(node)) return [firstGroup(node)]
  const kids = childrenOf(node)
  return stacks
    ? bottomGroups(kids[kids.length - 1], false)
    : kids.flatMap((kid) => bottomGroups(kid, true))
}

/** El nodo `node` con `px` más de alto, en sus grupos del borde de abajo (`bottomGroups`): lo que apila
 *  (`stacks`) encima de ellos no cambia. Su propio `size`, quien lo tenga. */
function deepened(node: GridNode, stacks: boolean, px: number): GridNode {
  if (isLeaf(node)) return node
  const kids = childrenOf(node)
  if (!stacks) return { ...node, data: kids.map((kid) => deepened(kid, true, px)) } as GridNode
  const last = kids[kids.length - 1]
  const data = [...kids.slice(0, -1), { ...deepened(last, false, px), size: (last.size ?? 0) + px }]
  return { ...node, data } as GridNode
}

/** Pone el pliegue a la disposición `layout`: la fila de arriba mide `fold` (el alto de la ventana
 *  bajo el header y la barra), nunca menos que el mínimo de sus grupos; las de debajo, su alto de
 *  ahora en px, nunca menos que su mínimo. Los mínimos, de `minimum` (de fábrica, los de
 *  MIN_HEIGHT).
 *
 *  Con `placed` (los `tops` del pliegue de antes, de las columnas que siguen como estaban:
 *  `columnShapes`), cuando lo que cambia no es la ventana, sino un mínimo u otra columna: una fila de arriba que ya no mide lo que le dio el pliegue (se arrastró su separador)
 *  conserva el alto que tiene, o sube justo a su mínimo si ya no llega.
 *  Las demás
 *  vuelven al pliegue con su mínimo nuevo.
 *
 *  Las columnas son la raíz, si apila sus hijos, o cada hija de la raíz, si los pone uno al lado
 *  de otro (lo de fábrica, Hd-29: [Chart | Equity | Trades] y, al lado, [Run | Trials]). En una
 *  columna que apila, el hijo de arriba es la fila de arriba y los demás, lo de debajo. Un grupo
 *  solo en su columna mide la zona entera, salvo que `ends` lo haga acabar antes (de fábrica, el de
 *  Chart y Run · Trials plegado: `endsAlone`). La zona es lo que pide la columna que más pide; las
 *  demás no estiran nada para llegar: dockview las sigue midiendo hasta el fondo, y debajo de lo
 *  que se ve de ellas queda fondo de página (`ended`; en una columna que apila, debajo de su último
 *  grupo, que dockview mide con ese fondo y se ve en su alto). Dentro de la fila de arriba, lo que
 *  apila conserva sus proporciones. Los tamaños, enteros.
 *
 *  Entre dos grupos seguidos hay `gap` px (DOCK_GAP), que cuentan en la zona y en los mínimos y no
 *  son de ninguno: los tamaños, los de `layout` y los que devuelve, son los que se ven, que es como
 *  los da y los guarda dockview (`toJSON`). Para ponérselos, withGaps. */
export function foldLayout(
  layout: SerializedDockview,
  fold: number,
  minimum: Minimum = byContent,
  ends: Ends = endsAlone(false),
  placed?: readonly GroupHeight[],
  gap = 0,
): Folded {
  const { root, columns, stacks, split, alone } = columnsOf(layout)
  const minimumOf = (node: GridNode, stacked: boolean) =>
    nodeMinimum(layout, node, stacked, minimum, gap)
  const heightsBelow = (column: GridNode) =>
    split(column)
      ? childrenOf(column)
          .slice(1)
          .map((child) => Math.max(Math.round(child.size ?? 0), minimumOf(child, false)))
      : []
  /** La fila de arriba de una columna que apila (su primer hijo): su primer grupo, el alto que le
   *  da el pliegue (`atFold`) y el que se le da (`top`: ese o, si se arrastró, `placed`, el suyo).
   *  Varios gráficos uno encima de otro van dentro de la sección Chart (MC-0), un solo grupo. */
  const upperOf = (column: GridNode) => {
    const upper = childrenOf(column).slice(0, 1)
    const minimums = upper.map((child) => minimumOf(child, false))
    const least = sum(minimums)
    const atFold = foldOrMinimum(fold, least)
    const group = firstGroup(upper[0])
    const before = placed?.find((p) => p.group === group)?.height
    const now = sum(upper.map((child) => Math.round(child.size ?? 0)))
    const dragged = before !== undefined && Math.abs(now - before) > 1
    const top = dragged ? Math.max(now, least) : atFold
    const sizes = share(
      top,
      upper.map((child) => child.size ?? 0),
      minimums,
    )
    return { upper, group, atFold, top, sizes }
  }
  /** Lo que se ve de una columna que es un grupo solo que acaba antes del fondo; si no, null. */
  const seenOf = (column: GridNode) => {
    if (!alone(column)) return null
    const { views } = column.data as { views: string[] }
    const seen = ends(views.map((id) => layout.panels[id]?.contentComponent))
    return seen ? seen(fold, minimumOf(column, false)) : null
  }
  const needs = (column: GridNode) =>
    split(column)
      ? upperOf(column).top + sum(heightsBelow(column)) + gapsIn(childrenOf(column).length, gap)
      : (seenOf(column) ?? foldOrMinimum(fold, minimumOf(column, stacks(column))))
  const height = Math.max(0, ...columns.map(needs))
  const ended: Ended[] = []
  const tops: GroupHeight[] = []
  const rebuilt = (column: GridNode): GridNode => {
    if (!split(column)) {
      const seen = seenOf(column)
      if (seen !== null && seen < height)
        ended.push({
          group: firstGroup(column),
          background: height - seen,
          column: columnKey(column),
        })
      return scaled(column, height, stacks(column), gap, minimumOf)
    }
    const { group: first, atFold, top, sizes: upperSizes } = upperOf(column)
    const sizes = [...upperSizes, ...heightsBelow(column)]
    tops.push({ group: first, height: atFold })
    const data = childrenOf(column).map((child, i) => ({
      ...scaled(child, sizes[i], false, gap, minimumOf),
      size: sizes[i],
    }))
    // Lo que le falta para el fondo de la zona, a los del borde de abajo, que lo enseñan como fondo.
    const background = height - top - sum(sizes.slice(1)) - gapsIn(data.length, gap)
    if (background <= 0) return { ...column, data } as GridNode
    for (const group of bottomGroups(data[data.length - 1], false))
      ended.push({ group, background, column: columnKey(column) })
    return deepened({ ...column, data } as GridNode, true, background)
  }
  const newRoot =
    columns[0] === root
      ? rebuilt(root)
      : ({ ...root, size: height, data: columns.map(rebuilt) } as GridNode)
  return {
    height,
    layout: { ...layout, grid: { ...layout.grid, root: newRoot, height } },
    ended,
    tops,
  }
}

/** La disposición `layout`, como la da dockview, sin el fondo de página de `ended` (foldLayout): lo
 *  de debajo de cada columna, con su alto propio. Es lo que se guarda y lo que se vuelve a plegar:
 *  si no, ese fondo se le sumaría a lo de debajo. Solo en la columna en que se puso: un grupo
 *  movido entero (dockview le deja su id) no pierde el fondo de su sitio de antes. */
export function withoutBackground(
  layout: SerializedDockview,
  ended: readonly Ended[],
): SerializedDockview {
  if (ended.length === 0) return layout
  const { root, columns, split } = columnsOf(layout)
  const own = (column: GridNode): GridNode => {
    if (!split(column)) return column
    const key = columnKey(column)
    const background = new Map(
      ended.filter((e) => e.column === key).map(({ group, background: b }) => [group, b]),
    )
    const kids = childrenOf(column)
    const last = kids[kids.length - 1]
    const extra = Math.max(0, ...bottomGroups(last, false).map((g) => background.get(g) ?? 0))
    return extra === 0 ? column : deepened(column, true, -extra)
  }
  const newRoot =
    columns[0] === root ? own(root) : ({ ...root, data: columns.map(own) } as GridNode)
  return { ...layout, grid: { ...layout.grid, root: newRoot } }
}

/** El nodo `node`, que pasa a medir `height` de alto: si apila sus hijos (`stacks`), los reparten,
 *  sin los huecos (`gap`), en sus proporciones de ahora (en enteros, el resto al último) y ninguno por
 *  debajo de su mínimo (`least`): dockview no se lo daría, y se lo quitaría a la fila de debajo. Si no,
 *  cada uno mide ese alto y se mira dentro de él. */
function scaled(
  node: GridNode,
  height: number,
  stacks: boolean,
  gap: number,
  least: (node: GridNode, stacks: boolean) => number,
): GridNode {
  if (isLeaf(node)) return node
  const kids = childrenOf(node)
  if (!stacks)
    return {
      ...node,
      data: kids.map((child) => scaled(child, height, true, gap, least)),
    } as GridNode
  const weights = kids.map((child) => child.size ?? 0)
  const total = sum(weights) || 1
  const room = height - gapsIn(kids.length, gap)
  // Un px de menos en cada uno es de haberlos leído redondeados: reescalar por eso los movía en cada vuelta.
  const scale = Math.abs(room - total) <= kids.length ? 1 : room / total
  let sizes = weights.map((weight) => Math.round(scale * weight))
  sizes[kids.length - 1] = room - sum(sizes.slice(0, -1))
  const minimums = kids.map((child) => least(child, false))
  if (sizes.some((size, i) => size < minimums[i])) sizes = share(room, weights, minimums)
  const data = kids.map((child, i) => ({
    ...scaled(child, sizes[i], false, gap, least),
    size: sizes[i],
  }))
  return { ...node, data } as GridNode
}

/** Lo que dockview le suma a cada uno de `n` grupos seguidos para sus huecos: reparte la rama como si
 *  no los hubiera y luego le quita a cada uno su parte de ellos. */
export const gapShare = (n: number, gap: number) => gapsIn(n, gap) / Math.max(1, n)

/** Lo mismo para lo alto, `total` px entre `n`, en enteros: dockview trabaja en ellos, y con tres apilados
 *  (8 px: 2,67 cada uno) redondeaba por su cuenta y el último perdía un píxel en cada recarga. Los que
 *  sobran, a los primeros. */
const wholeShares = (total: number, n: number): number[] =>
  Array.from({ length: n }, (_, i) => Math.floor(total / n) + (i < total % n ? 1 : 0))

/** La disposición `layout` que da dockview, con los altos que se le pidieron (withGaps, wholeShares): los
 *  que se ven se pueden ir hasta 0,67 px de ellos. */
export function wholeHeights(layout: SerializedDockview, gap: number): SerializedDockview {
  const walk = (node: GridNode, stacks: boolean): GridNode => {
    if (isLeaf(node)) return node
    const kids = childrenOf(node)
    const lost = gapShare(kids.length, gap)
    const shares = wholeShares(gapsIn(kids.length, gap), kids.length)
    const data = kids.map((child, i) => ({
      ...walk(child, !stacks),
      size: stacks ? Math.round((child.size ?? 0) + lost) - shares[i] : child.size,
    }))
    return { ...node, data } as GridNode
  }
  const { root, orientation } = layout.grid
  return { ...layout, grid: { ...layout.grid, root: walk(root, orientation === 'VERTICAL') } }
}

/** La disposición `layout` con los tamaños que hay que darle a dockview (`fromJSON`) para que en una
 *  zona de `width` px de ancho y del alto de `layout` se vean los suyos. Dockview guarda los que se
 *  ven, pero al leerlos los toma por los de antes de quitarles los huecos (gapShare): sin esto, cada
 *  recarga le quitaría un píxel al grupo estrecho para dárselo al ancho. Los anchos se escalan a
 *  `width` en su proporción; los altos llegan ya a su medida (foldLayout). */
export function withGaps(
  layout: SerializedDockview,
  width: number,
  gap: number,
): SerializedDockview {
  /** `along`, lo que mide `node` en la dirección en que pone sus hijos; `across`, en la otra. */
  const walk = (node: GridNode, along: number, across: number, stacked: boolean): GridNode => {
    if (isLeaf(node)) return node
    const kids = childrenOf(node)
    const total = sum(kids.map((child) => child.size ?? 0))
    const gaps = gapsIn(kids.length, gap)
    const room = along - gaps
    const shares = wholeShares(gaps, kids.length)
    const data = kids.map((child, i) => {
      const own = total > 0 ? (room * (child.size ?? 0)) / total : room / kids.length
      const share = stacked ? shares[i] : gapShare(kids.length, gap)
      return { ...walk(child, across, own, !stacked), size: own + share }
    })
    return { ...node, data } as GridNode
  }
  const { root, orientation, height } = layout.grid
  const stacks = orientation === 'VERTICAL'
  const newRoot = stacks ? walk(root, height, width, true) : walk(root, width, height, false)
  return { ...layout, grid: { ...layout.grid, root: newRoot, width } }
}

/** El alto (`stacked`) o el ancho de cada grupo de `layout` (la que da dockview), por su id, tal como
 *  dockview lo lleva: el de su fila o columna, antes de quitarle su parte de los huecos (`gap`). */
export function givenSizes(
  layout: SerializedDockview,
  gap: number,
  stacked: boolean,
): Map<string, number> {
  const sizes = new Map<string, number>()
  const walk = (node: GridNode, along: boolean, size: number) => {
    if (isLeaf(node)) return void sizes.set(firstGroup(node), size)
    const kids = childrenOf(node)
    const lost = gapShare(kids.length, gap)
    for (const kid of kids) walk(kid, !along, along ? Math.round((kid.size ?? 0) + lost) : size)
  }
  const { root, height, width, orientation } = layout.grid
  walk(root, (orientation === 'VERTICAL') === stacked, stacked ? height : width)
  return sizes
}

/** Qué paneles tiene el grupo `node`; el orden de sus pestañas no cuenta. */
const viewsKey = (node: GridNode) => `${(node.data as { views: string[] }).views.toSorted()}`

/** Si `a` y `b` tienen los mismos grupos, con los mismos paneles, en el mismo sitio y con los mismos
 *  tamaños: un panel que se va o llega cambia el reparto aunque no mueva nada. */
export function sameSizes(a: SerializedDockview, b: SerializedDockview): boolean {
  const sizes = (node: GridNode): unknown =>
    isLeaf(node)
      ? [firstGroup(node), viewsKey(node), node.size]
      : [node.size, ...childrenOf(node).map(sizes)]
  return JSON.stringify(sizes(a.grid.root)) === JSON.stringify(sizes(b.grid.root))
}

/** Un tamaño que pedirle a dockview (`resizes`): el de un grupo, o los de varios a la vez, y `rest`,
 *  lo que cede a los huecos la columna que forman. */
export interface Resize {
  groups: { group: string; size: number }[]
  rest: number
}

/** Lo que hay que pedirle a dockview, y en qué orden, para que cada fila de `layout` (con los tamaños de
 *  withGaps) quede en su alto (`stacked`) o cada columna en su ancho. Una fila es de un grupo, o de
 *  varios al lado: se pide por uno que la llene entera. Si en ella todos comparten columna, por los
 *  de una, a la vez, que suman el suyo menos `rest`. De fuera adentro y de arriba abajo, sin la
 *  última de cada rama, que se queda con lo que sobra: así ninguna mueve a la que ya está puesta. */
export function resizes(layout: SerializedDockview, stacked: boolean): Resize[] {
  const out: Resize[] = []
  /** Los que llenan la fila `row`, de `size` px. */
  const filling = (row: GridNode, size: number): Resize['groups'] => {
    if (isLeaf(row)) return [{ group: firstGroup(row), size }]
    const kids = childrenOf(row)
    const whole = kids.find(isLeaf)
    if (whole) return [{ group: firstGroup(whole), size }]
    return childrenOf(kids[0]).flatMap((kid) => filling(kid, Math.round(kid.size ?? 0)))
  }
  const walk = (node: GridNode, along: boolean) => {
    if (isLeaf(node)) return
    const kids = childrenOf(node)
    if (along)
      for (const kid of kids.slice(0, -1)) {
        const size = Math.round(kid.size ?? 0)
        const groups = filling(kid, size)
        out.push({ groups, rest: size - sum(groups.map((g) => g.size)) })
      }
    for (const kid of kids) walk(kid, !along)
  }
  walk(layout.grid.root, (layout.grid.orientation === 'VERTICAL') === stacked)
  return out
}

/** Lo que hay que sumarle al mínimo de cada grupo de `layout`, por su id, para que con los huecos
 *  (`gap`) siga llegando a él: dockview los compara con el tamaño de antes de quitárselos. Con `whole`, lo
 *  que se le da de más (en enteros: wholeShares) y no lo que le quita. */
export function gapExtras(
  layout: SerializedDockview,
  gap: number,
  whole = false,
): Map<string, number> {
  const extras = new Map<string, number>()
  const walk = (node: GridNode, extra: number, stacks: boolean) => {
    if (isLeaf(node)) return void extras.set(firstGroup(node), extra)
    const kids = childrenOf(node)
    // Lo que le quitan a la rama entera, entre los suyos.
    const total = gapsIn(kids.length, gap) + extra
    const shares = whole ? wholeShares(total, kids.length) : kids.map(() => total / kids.length)
    for (const [i, child] of kids.entries()) walk(child, stacks ? shares[i] : extra, !stacks)
  }
  walk(layout.grid.root, 0, layout.grid.orientation === 'VERTICAL')
  return extras
}

/** El alto de la zona con un grupo maximizado: el que queda bajo las barras (`fold`), o el
 *  mínimo del grupo (`minimum`) si es más. */
export function maximizedHeight(fold: number, minimum: number): number {
  return foldOrMinimum(fold, minimum)
}
