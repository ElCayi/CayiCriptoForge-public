// La rejilla de dockview de verdad, sin navegador: un DOM de mentira, lo justo para que reparta tamaños,
// y encima el reparto del panel (pageheight.ts, sashes.ts y groupsizes.ts, los de verdad). Lo que aquí es
// copia es el orden de `fold`, `prepare` y `fit` de workspace.ts: si cambia allí, aquí también.

import './src-imports.mjs'

class FakeElement {
  constructor(tag) {
    this.tagName = tag.toUpperCase()
    this.kids = []
    this.parentElement = null
    this.listeners = {}
    this.style = { setProperty() {}, removeProperty() {} }
    this.ownerDocument = globalThis.document
    const names = new Set()
    this.classList = {
      add: (...all) => {
        for (const name of all) names.add(name)
      },
      remove: (...all) => {
        for (const name of all) names.delete(name)
      },
      toggle: (name, on = !names.has(name)) => (on ? names.add(name) : names.delete(name)),
      contains: (name) => names.has(name),
    }
  }
  get children() {
    return Object.assign([...this.kids], { item: (i) => this.kids[i] ?? null })
  }
  get firstElementChild() {
    return this.kids[0] ?? null
  }
  get lastElementChild() {
    return this.kids.at(-1) ?? null
  }
  get nextElementSibling() {
    const { kids } = this.parentElement
    return kids[kids.indexOf(this) + 1] ?? null
  }
  appendChild(element) {
    return this.insertBefore(element, null)
  }
  insertBefore(element, next) {
    element.remove()
    const at = this.kids.indexOf(next)
    this.kids.splice(at < 0 ? this.kids.length : at, 0, element)
    element.parentElement = this
    return element
  }
  remove() {
    if (this.parentElement) this.parentElement.kids.splice(this.parentElement.kids.indexOf(this), 1)
    this.parentElement = null
  }
  addEventListener(type, listener) {
    this.listeners[type] ??= new Set()
    this.listeners[type].add(listener)
  }
  removeEventListener(type, listener) {
    this.listeners[type]?.delete(listener)
  }
  dispatch(type, event = {}) {
    for (const listener of [...(this.listeners[type] ?? [])]) listener({ target: this, ...event })
  }
  querySelectorAll() {
    return []
  }
}
globalThis.document = new FakeElement('#document')
document.createElement = (tag) => new FakeElement(tag)
globalThis.Document ??= class {}
globalThis.ShadowRoot ??= class {}
globalThis.Node ??= { ELEMENT_NODE: 1 }

const { Gridview, Sizing } = await import('dockview-core')
const {
  columnShapes,
  endsAlone,
  foldLayout,
  gapExtras,
  groupMinimum,
  sameSizes,
  wholeHeights,
  withGaps,
  withoutBackground,
} = await import('../src/pageheight.ts')
const { fillingGaps, hasNewGroup } = await import('../src/sashes.ts')
const { holdOthers, setSizes } = await import('../src/groupsizes.ts')

export const GAP = 4
const NO_LIMIT = Number.MAX_SAFE_INTEGER

/** Un grupo con sus pestañas (`views`): lo que Gridview y groupsizes.ts le piden. */
class Group {
  constructor({ id, views }) {
    this.id = id
    this.views = views
    this.element = document.createElement('div')
    this.minimumWidth = 100
    this.minimumHeight = 100
    this.maximumWidth = NO_LIMIT
    this.maximumHeight = NO_LIMIT
    const listeners = new Set()
    this.onDidChange = (listener) => {
      listeners.add(listener)
      return { dispose: () => listeners.delete(listener) }
    }
    const fire = (event) => {
      for (const listener of listeners) listener(event)
    }
    this.api = {
      setSize: (size) => fire(size),
      setConstraints: (limits) => {
        Object.assign(this, limits)
        fire(undefined)
      },
    }
  }
  layout(width, height) {
    this.width = width
    this.height = height
  }
  setVisible() {}
  toJSON() {
    return { views: [...this.views], activeView: this.views[0], id: this.id }
  }
}

const isBranch = (node) => node.children !== undefined

/** Los bordes de `grid`: cada uno, la rama en que está (`path`) y su sitio en ella. */
export function bordersOf(grid) {
  const walk = (node, path) =>
    isBranch(node)
      ? [
          ...node.children.slice(1).map((_, index) => ({ path, index })),
          ...node.children.flatMap((kid, i) => walk(kid, [...path, i])),
        ]
      : []
  return walk(grid.root, [])
}

/** Los grupos de `grid` que tocan un borde, por su sitio en el árbol y no por sus tamaños. */
export function touchingIn(grid, { path, index }) {
  const branch = grid.getNode(path)[1]
  const walk = (node, last) => {
    if (!isBranch(node)) return [node.view.id]
    if (node.orientation !== branch.orientation)
      return node.children.flatMap((kid) => walk(kid, last))
    return walk(last ? node.children.at(-1) : node.children[0], last)
  }
  return [...walk(branch.children[index], true), ...walk(branch.children[index + 1], false)]
}

/** Arrastra un borde de `grid` `by` px, en cinco pasos, como holdWhileDragged (groupsizes.ts); con 0, un clic. `groups`,
 *  lo que groupsizes.ts le pide a la rejilla. */
export function dragIn(grid, groups, { path, index }, by, gap) {
  const sash = grid.getNode(path)[1].element.kids[0].kids[0].kids[index]
  const held = holdOthers(groups, path, index, gap)
  sash.dispatch('pointerdown', { clientX: 0, clientY: 0 })
  for (let step = 1; by !== 0 && step <= 5; step++) {
    const at = (by * step) / 5
    document.dispatch('pointermove', { clientX: at, clientY: at })
  }
  held.release()
  document.dispatch('pointerup')
}

/** La rejilla de los gráficos de la sección Chart de `json` (gridJson, multichart.ts), en `width` ×
 *  `height`: `grid`, y lo que groupsizes.ts le pide (`layout` y `group`). */
export function chartGrid({ grid: json }, width, height) {
  const groups = new Map()
  const grid = new Gridview(true, {}, json.orientation, false, 0)
  grid.deserialize(json, {
    fromJSON: ({ data }) => {
      const group = new Group({ id: data.id, views: [data.id] })
      group.minimumHeight = data.minimumHeight
      group.minimumWidth = data.minimumWidth
      groups.set(data.id, group)
      return group
    },
  })
  grid.layout(width, height)
  return {
    grid,
    layout: () => ({ grid: grid.serialize() }),
    group: (id) => groups.get(id),
    seen: () => Object.fromEntries([...groups].map(([id, g]) => [id, [g.width, g.height]])),
  }
}

/** Una página con los paneles en `layout` (como la guardada), de `width` de ancho y con el pliegue en
 *  `fold`: se abre como la abre el panel. Cada grupo se llama como sus paneles ('price+equity'). */
export class GridPage {
  constructor(layout, width, fold) {
    this.width = width
    this.foldAt = fold
    this.open(layout)
  }

  /** La abre de nuevo, con lo que guardaría ahora (recargar). */
  reload() {
    this.open(this.saved())
  }

  open(saved) {
    this.ended = []
    const folded = this.folded(saved)
    this.countGaps(saved)
    this.ended = folded.ended
    this.tops = folded.tops
    this.columns = columnShapes(saved)
    this.sizesBefore = null
    this.chosen = null
    const { grid } = withGaps(folded.layout, this.width, GAP)
    this.groups = new Map()
    this.grid = new Gridview(true, {}, grid.orientation, false, GAP)
    this.grid.deserialize(grid, {
      fromJSON: ({ data }) => {
        const group = new Group(data)
        this.groups.set(data.id, group)
        return group
      },
    })
    this.panels = saved.panels
    this.fold()
  }

  /** La disposición, como la da dockview. */
  layout() {
    return { grid: this.grid.serialize(), panels: this.panels }
  }

  group(id) {
    return this.groups.get(id)
  }

  /** Lo que se guardaría. */
  saved() {
    return withoutBackground(wholeHeights(this.layout(), GAP), this.ended)
  }

  folded(layout, placed) {
    return foldLayout(layout, this.foldAt, undefined, endsAlone(false), placed, GAP)
  }

  countGaps(layout) {
    this.extras = gapExtras(layout, GAP, true)
  }

  constrain() {
    for (const group of this.groups.values()) {
      const background = this.ended.find((e) => e.group === group.id)?.background ?? 0
      const minimumHeight =
        groupMinimum(group.views.map((id) => ({ id, component: id }))) +
        background +
        (this.extras.get(group.id) ?? 0)
      if (group.minimumHeight !== minimumHeight) group.api.setConstraints({ minimumHeight })
    }
  }

  /** Como `fold`, que conserva lo arrastrado salvo que cambie la ventana (`byWindow`). */
  fold(byWindow = false) {
    const now = this.saved()
    let layout = now
    if (byWindow) layout = this.chosen ?? now
    else if (this.sizesBefore) {
      const arrived = this.arrival && hasNewGroup(this.sizesBefore, now) ? this.arrival : null
      layout = fillingGaps(this.sizesBefore, now, GAP, arrived)
    }
    this.countGaps(layout)
    this.constrain()
    const before = this.columns
    this.columns = columnShapes(layout)
    const same = ({ group }) => before.get(group) === this.columns.get(group)
    const folded = this.folded(layout, byWindow ? undefined : this.tops.filter(same))
    this.ended = folded.ended
    this.tops = folded.tops
    this.constrain()
    this.grid.layout(this.width, folded.height)
    setSizes(this, folded.layout, true, this.width, GAP)
    if (layout !== now) setSizes(this, folded.layout, false, this.width, GAP)
    this.settled(byWindow)
  }

  /** Lo que `settled`. */
  settled(byWindow = false) {
    const now = this.saved()
    const same = this.sizesBefore && sameSizes(now, this.sizesBefore)
    if (!this.chosen || !(byWindow || same)) this.chosen = now
    this.sizesBefore = now
  }

  /** Cambia la ventana: el ancho y el pliegue. */
  resize(width, fold) {
    this.width = width
    this.foldAt = fold
    this.fold(true)
  }

  /** Deja en el grupo `id` las pestañas `views`: cerrar una, o abrirla en él. */
  setViews(id, views) {
    this.groups.get(id).views = views
    this.fold()
  }

  /** Cierra el grupo `id`, como dockview al cerrar su último panel. */
  close(id) {
    this.grid.remove(this.groups.get(id), Sizing.Distribute)
    this.groups.delete(id)
    this.fold()
  }

  /** Los grupos de la rama o el grupo que está en `path`. */
  under(path) {
    const walk = (node) => (isBranch(node) ? node.children.flatMap(walk) : [node.view.id])
    return walk(this.grid.getNode(path)[1])
  }

  /** Suelta el panel `id` en el borde `side` ('left', 'right', 'top' o 'bottom') de toda la zona, como
   *  dockview: el grupo nuevo, a partes iguales con los de la raíz, y el suyo, si se quedó vacío, fuera.
   *  Con uno maximizado (`maximized`), sale de él y avisa antes de añadir nada. */
  dropAtEdge(id, side, maximized = false) {
    const first = side === 'left' || side === 'top'
    this.arrival = first ? 'first' : 'last'
    if (maximized) this.fold()
    const from = [...this.groups.values()].find(({ views }) => views.includes(id))
    const upright = side === 'top' || side === 'bottom'
    this.grid.normalize()
    if (upright !== (this.grid.orientation === 'VERTICAL'))
      this.grid.insertOrthogonalSplitviewAtRoot()
    const group = new Group({ id: `new-${id}`, views: [id] })
    this.groups.set(group.id, group)
    this.grid.addView(group, Sizing.Distribute, [first ? 0 : this.grid.length])
    from.views = from.views.filter((view) => view !== id)
    if (from.views.length === 0) {
      this.grid.remove(from, Sizing.Distribute)
      this.groups.delete(from.id)
    }
    this.fold()
    this.arrival = null
  }

  /** Los bordes (bordersOf). */
  borders() {
    return bordersOf(this.grid)
  }

  /** Arrastra un borde `by` px, en cinco pasos, como holdWhileDragged (groupsizes.ts); con 0, un clic. */
  drag(border, by) {
    dragIn(this.grid, this, border, by, GAP)
    this.settled()
  }

  /** Los que tocan un borde, por su sitio en el árbol y no por sus tamaños. */
  touching(border) {
    return touchingIn(this.grid, border)
  }

  /** El alto de cada fila de debajo del pliegue, sin el fondo de página de debajo. */
  rowsBelow() {
    const { root, orientation } = this.saved().grid
    const columns = orientation === 'VERTICAL' ? [root] : root.data
    return columns.flatMap(({ type, data }) =>
      type === 'leaf' ? [] : data.slice(1).map((row) => row.size),
    )
  }

  /** Lo que se ve de cada grupo: [ancho, alto], sin el fondo de página de debajo. */
  seen() {
    return Object.fromEntries(
      [...this.groups.values()].map(({ id, width, height }) => {
        const background = this.ended.find((e) => e.group === id)?.background ?? 0
        return [id, [width, height - background]]
      }),
    )
  }
}

const PANELS = ['price', 'equity', 'trades', 'run', 'trials']

/** Los árboles de `n` grupos que puede dar dockview: cada rama, dos hijos o más, y una rama de otra al
 *  revés que ella (45 con cinco, por cada dirección de la raíz). Una hoja es null. */
function shapes(n) {
  if (n === 1) return [null]
  /** Las listas de árboles que suman `left` grupos; la entera (un hijo solo) no es una rama. */
  const rows = (left) =>
    left === 0
      ? [[]]
      : Array.from({ length: left }, (_, i) => i + 1)
          .filter((size) => size < n)
          .flatMap((size) =>
            shapes(size).flatMap((first) => rows(left - size).map((rest) => [first, ...rest])),
          )
  return rows(n)
}

/** Todas las disposiciones de 2 a 5 grupos (120), con su nombre: H[…] pone uno al lado de otro y V[…],
 *  uno encima de otro. `px`, lo que mide a lo alto cada grupo; con 0, su mínimo. */
export function everyLayout(px = 300) {
  const out = []
  for (let n = 2; n <= PANELS.length; n++)
    for (const shape of shapes(n))
      for (const stacks of [false, true]) {
        const names = PANELS.slice(0, n)
        const text = (node, down) =>
          node
            ? `${down ? 'V' : 'H'}[${node.map((kid) => text(kid, !down)).join(' ')}]`
            : names.shift()
        const name = text(shape, stacks)
        out.push({ name, layout: layoutOf(name, px) })
      }
  return out
}

/** La disposición guardada del árbol `name` (`H[V[price+equity trades] run]`), con cada grupo de `px` de alto (0:
 *  tan poco que al abrirla suben a su mínimo) y las columnas de una rama, iguales. */
export function layoutOf(name, px = 300) {
  const tokens = name.match(/[HV]\[|\]|[\w+]+/g)
  const read = () => {
    const token = tokens.shift()
    if (!token.endsWith('[')) return { id: token }
    const kids = []
    while (tokens[0] !== ']') kids.push(read())
    tokens.shift()
    return { stacks: token === 'V[', kids }
  }
  const tall = (node) => {
    if (node.id) return px || 1
    const all = node.kids.map(tall)
    return node.stacks ? all.reduce((a, b) => a + b + GAP) : Math.max(...all)
  }
  const build = (node, width, height, size) => {
    if (node.id)
      return {
        type: 'leaf',
        size,
        data: { views: node.id.split('+'), activeView: node.id, id: node.id },
      }
    const n = node.kids.length
    const own = (width - GAP * (n - 1)) / n
    const total = node.kids.map(tall).reduce((a, b) => a + b, 0)
    const data = node.kids.map((kid) => {
      if (!node.stacks) return build(kid, own, height, own)
      const h = Math.round(((height - GAP * (n - 1)) * tall(kid)) / total)
      return build(kid, width, h, h)
    })
    return { type: 'branch', size, data }
  }
  const tree = read()
  const [width, height] = [1272, tall(tree)]
  const root = build(tree, width, height, tree.stacks ? width : height)
  return {
    grid: { root, width, height, orientation: tree.stacks ? 'VERTICAL' : 'HORIZONTAL' },
    panels: Object.fromEntries(PANELS.map((id) => [id, { id, contentComponent: id }])),
  }
}
