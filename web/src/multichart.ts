// Las disposiciones del menú Multi Chart:
// de 1 a 4 gráficos,
// en columnas, en filas, uno grande y los demás al lado o debajo, y la rejilla de 2×2. Desde MC-0
// van dentro de una sola sección Chart (chartsection.ts), en
// su rejilla. Aquí, sin DOM: qué forma tiene cada una, en qué puesto va cada gráfico, sus tamaños
// como partes (lo que se guarda en `panel.section`), cuál sale al añadir o quitar uno (Alt+N, Alt+W)
// y, para convertir lo guardado antes de MC-0 (saved.ts), cómo se reconoce una en una disposición
// de dockview con los gráficos como paneles.

import type { Orientation, SerializedDockview, SerializedGridviewComponent } from 'dockview-core'

/** Una forma: un gráfico ('C') o varias, una al lado de otra (`row`) o una encima de otra
 *  (`column`). */
export type Shape = 'C' | { row: Shape[] } | { column: Shape[] }

/** Dónde se pone un gráfico respecto a otro ya puesto: a su derecha o debajo. */
export type Side = 'right' | 'bottom'

/** Una disposición del menú Multi Chart. */
export interface ChartLayout {
  /** Su nombre fijo: el `data-layout` de su botón en el menú. */
  id: string
  /** Cuántos gráficos tiene. */
  count: number
  /** Lo que dice al pasar el ratón y para quien no lo ve (interfaz: en inglés). */
  label: string
  /** Su forma; `also`, otra que es la misma a la vista (la rejilla, por columnas o por filas). */
  shape: Shape
  also?: Shape
  /** Cómo se colocan sus gráficos, del segundo en adelante: el n-ésimo, al lado `side` del gráfico
   *  `of` (su puesto), ya colocado. */
  steps: { of: number; side: Side }[]
  /** La parte del ancho (con `row` arriba) o del alto (con `column`) del primero, el grande; sin
   *  ella, todos iguales. */
  first?: number
}

const C = 'C'
const row = (...shapes: Shape[]): Shape => ({ row: shapes })
const column = (...shapes: Shape[]): Shape => ({ column: shapes })
const chain = (n: number, side: Side) => Array.from({ length: n - 1 }, (_, i) => ({ of: i, side }))

/** Las del menú, por número de gráficos: las de su captura hasta 4. */
export const LAYOUTS: readonly ChartLayout[] = [
  { id: '1', count: 1, label: 'One chart', shape: C, steps: [] },
  {
    id: '2-columns',
    count: 2,
    label: 'Two side by side',
    shape: row(C, C),
    steps: chain(2, 'right'),
  },
  {
    id: '2-rows',
    count: 2,
    label: 'Two, one above the other',
    shape: column(C, C),
    steps: chain(2, 'bottom'),
  },
  {
    id: '3-columns',
    count: 3,
    label: 'Three side by side',
    shape: row(C, C, C),
    steps: chain(3, 'right'),
  },
  {
    id: '3-rows',
    count: 3,
    label: 'Three, one above the other',
    shape: column(C, C, C),
    steps: chain(3, 'bottom'),
  },
  {
    id: '3-left',
    count: 3,
    label: 'One large on the left, two on the right',
    shape: row(C, column(C, C)),
    steps: [
      { of: 0, side: 'right' },
      { of: 1, side: 'bottom' },
    ],
    first: 0.5,
  },
  {
    id: '3-top',
    count: 3,
    label: 'One large on top, two below',
    shape: column(C, row(C, C)),
    steps: [
      { of: 0, side: 'bottom' },
      { of: 1, side: 'right' },
    ],
    first: 0.5,
  },
  {
    id: '4-grid',
    count: 4,
    label: 'Four in a 2 × 2 grid',
    shape: row(column(C, C), column(C, C)),
    also: column(row(C, C), row(C, C)),
    steps: [
      { of: 0, side: 'right' },
      { of: 0, side: 'bottom' },
      { of: 1, side: 'bottom' },
    ],
  },
  {
    id: '4-columns',
    count: 4,
    label: 'Four side by side',
    shape: row(C, C, C, C),
    steps: chain(4, 'right'),
  },
  {
    id: '4-left',
    count: 4,
    label: 'One large on the left, three on the right',
    shape: row(C, column(C, C, C)),
    steps: [
      { of: 0, side: 'right' },
      { of: 1, side: 'bottom' },
      { of: 2, side: 'bottom' },
    ],
    first: 0.5,
  },
  {
    id: '4-top',
    count: 4,
    label: 'One large on top, three below',
    shape: column(C, row(C, C, C)),
    steps: [
      { of: 0, side: 'bottom' },
      { of: 1, side: 'right' },
      { of: 2, side: 'right' },
    ],
    first: 0.5,
  },
]

type GridNode = SerializedDockview['grid']['root']
const isLeaf = (node: GridNode) => node.type === 'leaf'
const childrenOf = (node: GridNode) => node.data as GridNode[]
const viewsOf = (node: GridNode) => (node.data as { views: string[] }).views
/** Si algún grupo de `node` lleva un gráfico (un panel que dice `isChart`), en cualquier pestaña. */
const holdsChart = (node: GridNode, isChart: (id: string) => boolean): boolean =>
  isLeaf(node)
    ? viewsOf(node).some(isChart)
    : childrenOf(node).some((kid) => holdsChart(kid, isChart))

/** La parte de cada uno de `n` hijos: con `first`, el primero (el grande) esa y los demás lo que
 *  queda, a partes iguales; sin ella, todos iguales. */
function shares(n: number, first?: number): number[] {
  return Array.from({ length: n }, (_, i) =>
    first === undefined ? 1 / n : i === 0 ? first : (1 - first) / (n - 1),
  )
}

/** La forma de los gráficos de `layout` (los paneles que dice `isChart`; un grupo con uno cuenta
 *  como un gráfico, aunque lleve más pestañas, como Equity y Trades detrás del principal), o null
 *  si no tienen una: dentro de la rama más honda que los tiene a todos (chartSpan), los suyos van
 *  seguidos y sin nada más dentro. Lo que hay al lado (Run · Trials) o debajo (la equity
 *  arrastrada) no cuenta. */
export function shapeOf(
  layout: SerializedDockview,
  isChart: (id: string) => boolean,
): Shape | null {
  const has = (node: GridNode) => holdsChart(node, isChart)
  // Sin nada más que gráficos, salvo lo de debajo del último en una columna (la equity arrastrada
  // de un espacio de antes, que Multi Chart deja bajo el principal).
  const pure = (node: GridNode, rows: boolean): boolean => {
    if (isLeaf(node)) return viewsOf(node).some(isChart)
    const kids = childrenOf(node)
    const last = kids.findLastIndex(has)
    return (
      last >= 0 &&
      kids.slice(0, last + 1).every((kid) => pure(kid, !rows)) &&
      (!rows || last === kids.length - 1)
    )
  }
  const whole = (node: GridNode, rows: boolean): Shape => {
    if (isLeaf(node)) return C
    const shapes = childrenOf(node)
      .filter(has)
      .map((child) => whole(child, !rows))
    return shapes.length === 1 ? shapes[0] : (rows ? row : column)(...shapes)
  }
  const span = chartSpan(layout, isChart)
  // Sin tramo, todos en un solo grupo (uno) o ninguno.
  if (!span) return has(layout.grid.root) ? C : null
  const { kids, rows } = span
  if (!kids.every((kid) => pure(kid, !rows))) return null
  return (rows ? row : column)(...kids.map((kid) => whole(kid, !rows)))
}

/** La disposición del menú que tiene `layout`, o null si ninguna (ella ha arrastrado pestañas a
 *  otra forma). */
export function layoutOf(
  layout: SerializedDockview,
  isChart: (id: string) => boolean,
): ChartLayout | null {
  const shape = JSON.stringify(shapeOf(layout, isChart))
  return (
    LAYOUTS.find((l) => [l.shape, l.also].some((s) => s && JSON.stringify(s) === shape)) ?? null
  )
}

/** El tramo de la disposición donde están los gráficos: los hijos seguidos que los tienen, de la
 *  rama más honda que los tiene a todos, y si van uno al lado de otro (`rows`); null si no hay
 *  rama así (ninguno, o todos en un grupo). */
function chartSpan(
  layout: SerializedDockview,
  isChart: (id: string) => boolean,
): { kids: GridNode[]; rows: boolean } | null {
  const has = (node: GridNode) => holdsChart(node, isChart)
  let node = layout.grid.root
  let rows = layout.grid.orientation === 'HORIZONTAL'
  for (;;) {
    if (isLeaf(node)) return null
    const kids = childrenOf(node)
    const first = kids.findIndex(has)
    const last = kids.findLastIndex(has)
    if (first < 0) return null
    if (first < last) return { kids: kids.slice(first, last + 1), rows }
    node = kids[first]
    rows = !rows
  }
}

/** El dibujo de una disposición (`shape`), para su botón del menú: un recuadro de 16 × 16 con una
 *  raya por cada división, en trazo como los de style.css. Como data: URL de un SVG, para la máscara
 *  CSS (`--icon`). `first`, la parte del grande. */
export function layoutIcon(shape: Shape, first?: number): string {
  const lines: string[] = []
  const cut = (s: Shape, x: number, y: number, w: number, h: number, top: boolean) => {
    if (s === C) return
    const across = 'row' in s
    const kids = across ? s.row : s.column
    const length = across ? w : h
    const parts = shares(kids.length, top ? first : undefined)
    let at = 0
    kids.forEach((kid, i) => {
      const size = parts[i] * length
      if (i > 0) lines.push(across ? `M${x + at} ${y}v${h}` : `M${x} ${y + at}h${w}`)
      cut(
        kid,
        across ? x + at : x,
        across ? y : y + at,
        across ? size : w,
        across ? h : size,
        false,
      )
      at += size
    })
  }
  cut(shape, 2, 2, 12, 12, true)
  const svg =
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16' fill='none' stroke='black' " +
    `stroke-width='1.2'><rect x='2' y='2' width='12' height='12' rx='1'/><path d='${lines.join('')}'/></svg>`
  return `url("data:image/svg+xml,${encodeURIComponent(svg)}")`
}

/** Una disposición por su id (el `data-layout` de su botón), o undefined si no es del menú. */
export const layoutById = (id: unknown): ChartLayout | undefined => LAYOUTS.find((l) => l.id === id)

/** La de `n` gráficos en columnas (con uno, "1"): la de un enlace `charts=` y la de lo guardado
 *  antes de MC-0 con los gráficos arrastrados a otra forma. */
export const columnsOf = (n: number): ChartLayout =>
  layoutById(n <= 1 ? '1' : `${n}-columns`) ?? LAYOUTS[0]

/** Lo que sale de una disposición con un gráfico más (Alt+N), de su misma familia: columnas,
 *  columnas; filas, filas; el grande, el grande; de uno, dos en columnas. Tres en filas pasa a la
 *  rejilla (el menú no tiene cuatro en filas). Con 4, undefined: es el tope. */
const GROWN: Readonly<Record<string, string>> = {
  '1': '2-columns',
  '2-columns': '3-columns',
  '2-rows': '3-rows',
  '3-columns': '4-columns',
  '3-rows': '4-grid',
  '3-left': '4-left',
  '3-top': '4-top',
}

/** Y con uno menos (Alt+W): al revés; la rejilla pasa a uno grande a la izquierda y dos a la
 *  derecha, que conserva una columna de dos. */
const SHRUNK: Readonly<Record<string, string>> = {
  '2-columns': '1',
  '2-rows': '1',
  '3-columns': '2-columns',
  '3-rows': '2-rows',
  '3-left': '2-columns',
  '3-top': '2-rows',
  '4-grid': '3-left',
  '4-columns': '3-columns',
  '4-left': '3-left',
  '4-top': '3-top',
}

/** La disposición de `layout` con un gráfico más (`step` 1) o menos (-1), o undefined si no la
 *  hay (4 y uno más, 1 y uno menos). */
export const familyStep = (layout: ChartLayout, step: 1 | -1): ChartLayout | undefined =>
  layoutById((step > 0 ? GROWN : SHRUNK)[layout.id])

/** El árbol de una disposición con el puesto de cada gráfico en sus hojas (0, el principal; 1, el
 *  segundo…): la forma de `shape` armada con sus `steps`, cada uno partiendo la hoja de su `of`. */
export type SlotTree = number | { row: SlotTree[] } | { column: SlotTree[] }

/** El árbol de puestos de `layout` (SlotTree). */
export function slotTree(layout: ChartLayout): SlotTree {
  let tree: SlotTree = 0
  layout.steps.forEach(({ of, side }, i) => {
    tree = split(tree, of, i + 1, side === 'right' ? 'row' : 'column')
  })
  return tree
}

/** `tree` con la hoja `of` partida para poner `slot` a su derecha (`row`) o debajo (`column`): en
 *  su misma rama si va en ese sentido; si no, en una rama nueva con los dos. */
function split(tree: SlotTree, of: number, slot: number, kind: 'row' | 'column'): SlotTree {
  if (typeof tree === 'number') return tree === of ? pair(kind, [of, slot]) : tree
  const { across, kids } = branchOf(tree)
  const own = across ? 'row' : 'column'
  const at = kids.indexOf(of)
  if (at >= 0 && own === kind)
    return pair(own, [...kids.slice(0, at + 1), slot, ...kids.slice(at + 1)])
  return pair(
    own,
    kids.map((kid) => split(kid, of, slot, kind)),
  )
}

/** Una rama de un SlotTree con los hijos `kids`, uno al lado de otro (`row`) o uno encima de otro
 *  (`column`). */
const pair = (kind: 'row' | 'column', kids: SlotTree[]): SlotTree =>
  kind === 'row' ? { row: kids } : { column: kids }

/** Los hijos de una rama de un SlotTree, y si van uno al lado de otro. */
export const branchOf = (tree: Exclude<SlotTree, number>) =>
  'row' in tree ? { across: true, kids: tree.row } : { across: false, kids: tree.column }

/** La forma (Shape) de un árbol de puestos. */
export const shapeOfTree = (tree: SlotTree): Shape =>
  typeof tree === 'number'
    ? C
    : 'row' in tree
      ? row(...tree.row.map(shapeOfTree))
      : column(...tree.column.map(shapeOfTree))

/** Las partes de cada rama de `layout` (de su ancho o de su alto) en preorden, a partes iguales y
 *  el grande de arriba en la suya (`first`): lo de fábrica de `sizes` en `panel.section`. */
export function evenParts(layout: ChartLayout): number[][] {
  const parts: number[][] = []
  const walk = (tree: SlotTree, top: boolean) => {
    if (typeof tree === 'number') return
    const { kids } = branchOf(tree)
    parts.push(shares(kids.length, top ? layout.first : undefined))
    for (const kid of kids) walk(kid, false)
  }
  walk(slotTree(layout), true)
  return parts
}

/** Si `parts` son unas partes que valen para `layout`: una lista por rama, en preorden, con tantas
 *  como hijos, cada una entre 0 y 1 y sumando 1 (a una milésima). */
export function partsFit(parts: unknown, layout: ChartLayout): parts is number[][] {
  const shape = evenParts(layout)
  return (
    Array.isArray(parts) &&
    parts.length === shape.length &&
    parts.every(
      (p, i) =>
        Array.isArray(p) &&
        p.length === shape[i].length &&
        p.every((x) => typeof x === 'number' && x > 0 && x < 1) &&
        Math.abs(p.reduce((a: number, b: number) => a + b, 0) - 1) < 0.001,
    )
  )
}

/** Lo menos que mide de ancho un gráfico de la rejilla de la sección: su eje de precios y unas
 *  velas. */
export const CHART_MIN_WIDTH = 160

/** Los gráficos de `order` que comparten su columna con otro en `tree` (Hd-28a): los de una rama
 *  que apila. */
export function squeezedIn(tree: SlotTree, order: readonly string[]): Set<string> {
  const out = new Set<string>()
  const walk = (node: SlotTree, stacked: boolean) => {
    if (typeof node === 'number') {
      if (stacked && order[node]) out.add(order[node])
      return
    }
    const { across, kids } = branchOf(node)
    for (const kid of kids) walk(kid, stacked || !across)
  }
  walk(tree, false)
  return out
}

/** El alto mínimo de la rejilla de `tree` con los gráficos de `order`: en una rama que apila, la
 *  suma de sus hijos; en una que los pone uno al lado de otro, el mayor. */
export function treeMinimum(
  tree: SlotTree,
  order: readonly string[],
  minimumOf: (id: string) => number,
): number {
  if (typeof tree === 'number') return minimumOf(order[tree] ?? '')
  const { across, kids } = branchOf(tree)
  const mins = kids.map((kid) => treeMinimum(kid, order, minimumOf))
  return across ? Math.max(0, ...mins) : mins.reduce((a, b) => a + b, 0)
}

/** El tamaño de referencia de la rejilla que se pone: la rejilla de dockview reparte luego en el
 *  suyo, en proporción. */
const NOMINAL = 1000

/** La rejilla de dockview con los gráficos de `order` en los puestos de `tree`, cada rama repartida
 *  en sus partes `parts` (en preorden) y cada gráfico con su alto mínimo. */
export function gridJson(
  tree: SlotTree,
  order: readonly string[],
  parts: readonly number[][],
  minimumOf: (id: string) => number = () => 0,
): SerializedGridviewComponent {
  let next = 0
  type Node = SerializedGridviewComponent['grid']['root']
  const leaf = (slot: number, size: number): Node => {
    const id = order[slot]
    return {
      type: 'leaf',
      data: { id, component: 'chart', minimumHeight: minimumOf(id), minimumWidth: CHART_MIN_WIDTH },
      size,
    }
  }
  const build = (node: SlotTree, width: number, height: number, size: number): Node => {
    if (typeof node === 'number') return leaf(node, size)
    const { across, kids } = branchOf(node)
    const fractions = parts[next++] ?? kids.map(() => 1 / kids.length)
    const total = across ? width : height
    const sizes = wholeParts(total, fractions)
    return {
      type: 'branch',
      size,
      data: kids.map((kid, i) =>
        build(kid, across ? sizes[i] : width, across ? height : sizes[i], sizes[i]),
      ),
    }
  }
  if (typeof tree === 'number')
    return {
      grid: {
        root: { type: 'branch', size: NOMINAL, data: [leaf(tree, NOMINAL)] },
        width: NOMINAL,
        height: NOMINAL,
        orientation: 'HORIZONTAL' as Orientation,
      },
    }
  const across = 'row' in tree
  return {
    grid: {
      root: build(tree, NOMINAL, NOMINAL, NOMINAL),
      width: NOMINAL,
      height: NOMINAL,
      orientation: (across ? 'HORIZONTAL' : 'VERTICAL') as Orientation,
    },
  }
}

/** `total` px en las partes `fractions`, en enteros: cada una redondeada y la última con lo que
 *  sobra, para que sumen justo `total`. */
export function wholeParts(total: number, fractions: readonly number[]): number[] {
  let used = 0
  return fractions.map((f, i) => {
    const size = i === fractions.length - 1 ? total - used : Math.round(total * f)
    used += size
    return size
  })
}

/** Las partes de cada rama de la rejilla `json` (toJSON de dockview) en preorden, leyéndola con la
 *  forma de `tree`; null si no tiene esa forma. */
export function partsOf(json: SerializedGridviewComponent, tree: SlotTree): number[][] | null {
  type Node = SerializedGridviewComponent['grid']['root']
  const parts: number[][] = []
  const walk = (node: Node, t: SlotTree): boolean => {
    if (typeof t === 'number') return node.type === 'leaf'
    if (node.type !== 'branch') return false
    const { kids } = branchOf(t)
    const data = node.data as Node[]
    if (data.length !== kids.length) return false
    const sizes = data.map((d) => d.size ?? 0)
    const total = sizes.reduce((a, b) => a + b, 0)
    if (total <= 0) return false
    parts.push(sizes.map((s) => s / total))
    return data.every((d, i) => walk(d, kids[i]))
  }
  let root = json.grid.root
  // Un gráfico solo va en una rama con él dentro.
  if (typeof tree === 'number') return root.type === 'branch' ? [] : null
  // Una rama con una sola rama dentro: la de dentro es la del árbol.
  while (root.type === 'branch' && (root.data as Node[]).length === 1)
    root = (root.data as Node[])[0]
  return walk(root, tree) ? parts : null
}
