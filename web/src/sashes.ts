// Al arrastrar un borde, solo cambian de tamaño los grupos que lo tocan.
// dockview
// reparte lo que cambia una rama entre todos los suyos, en proporción, y cuando el de al lado llega a su
// mínimo empuja al siguiente. Aquí, los límites que hay que ponerles mientras dura (`limitsAt`). Y lo
// mismo al irse un grupo de su fila o columna, que dockview reparte entre todos por igual
// (`fillingGaps`). Sin dockview, para las pruebas (sashes.test.mjs); quien lo aplica, groupsizes.ts
// (`holdOthers`, `setSizes`); y cuándo, workspace.ts.

import type { SerializedDockview } from 'dockview-core'
import { childrenOf, type GridNode, gapShare, isLeaf } from './pageheight'

/** Los límites de un grupo en la dirección del borde, en px y como los cuenta dockview: antes de
 *  quitarle su parte de los huecos. Sin `maximum`, el que tuviera. */
export interface Limit {
  group: string
  minimum: number
  maximum?: number
}

/** Un grupo alrededor del borde, lo que mide y si llena él solo su lado (`whole`): el tamaño de los demás
 *  no es todo el de ese lado, porque su rama cede parte a los huecos. */
interface Around {
  group: string
  size: number
  whole: boolean
}

/** `px`, sin lo que se pierde al sumar partes de un hueco: dockview trabaja en enteros. */
const clean = (px: number) => (Math.abs(px - Math.round(px)) < 0.01 ? Math.round(px) : px)

/** Los límites para arrastrar el borde `index` (entre ese hijo y el siguiente) de la rama que está en
 *  `path` en la disposición `layout` (la que da dockview), y si el borde separa grupos apilados
 *  (`stacked`: los límites son altos) o uno al lado de otro (anchos). `gap`, el hueco; `least`, el
 *  mínimo que ya tiene un grupo en esa dirección.
 *
 *  Los que no tocan el borde quedan fijos en lo que miden. De los que lo tocan, el que llena él solo su
 *  lado lleva el mínimo que hace falta para que el borde se pare cuando alguno de los de su lado llegue
 *  al suyo; y si enfrente no hay uno así (dos columnas de dos), el máximo, para lo mismo. Con cinco
 *  paneles, al menos un lado lo tiene. */
export function limitsAt(
  layout: SerializedDockview,
  path: readonly number[],
  index: number,
  gap: number,
  least: (group: string, stacked: boolean) => number,
): { stacked: boolean; limits: Limit[] } {
  let branch = layout.grid.root
  for (const step of path) branch = childrenOf(branch)[step]
  const stacked = (layout.grid.orientation === 'VERTICAL') === (path.length % 2 === 0)
  const still: Around[] = []
  /** Reparte los grupos de `node`, que mide `size` en la dirección del borde, entre `touching` y
   *  `still`. `along`, si pone sus hijos en esa dirección; `side`, cuál de ellos toca el borde (null:
   *  ninguno); `share`, lo que cede cada hijo de la rama de esa dirección en que está. */
  const walk = (
    node: GridNode,
    along: boolean,
    side: 'first' | 'last' | null,
    size: number,
    whole: boolean,
    touching: Around[],
  ) => {
    if (isLeaf(node)) {
      const { id } = node.data as { id: string }
      ;(side ? touching : still).push({ group: id, size: clean(size), whole })
      return
    }
    const kids = childrenOf(node)
    if (!along) {
      for (const kid of kids) walk(kid, true, side, size, whole, touching)
      return
    }
    const own = gapShare(kids.length, gap)
    const at = side === 'first' ? 0 : side === 'last' ? kids.length - 1 : -1
    for (const [i, kid] of kids.entries())
      walk(kid, false, i === at ? side : null, (kid.size ?? 0) + own, false, touching)
  }
  const kids = childrenOf(branch)
  const own = gapShare(kids.length, gap)
  /** Los que tocan el borde a cada lado, y cuánto le queda al que menos hasta su mínimo. */
  const sides: { touching: Around[]; room: number }[] = []
  for (const [i, kid] of kids.entries()) {
    const touching: Around[] = []
    const side = i === index ? 'last' : i === index + 1 ? 'first' : null
    walk(kid, false, side, (kid.size ?? 0) + own, true, touching)
    if (!side) continue
    const room = Math.min(...touching.map((g) => g.size - least(g.group, stacked)))
    sides.push({ touching, room: Math.max(0, room) })
  }
  const limits: Limit[] = []
  for (const [i, { touching, room }] of sides.entries()) {
    const other = sides[1 - i]
    // Solo si allí no hay quien lo pare: un máximo de más lo llevaría también la rama que los envuelve.
    const stopped = other.touching.some((g) => g.whole)
    for (const { group, size } of touching.filter((g) => g.whole)) {
      const limit = { group, minimum: size - room }
      limits.push(stopped ? limit : { ...limit, maximum: size + other.room })
    }
  }
  for (const { group, size } of still) limits.push({ group, minimum: size, maximum: size })
  return { stacked, limits }
}

/** Los grupos de `node`, por su id. */
const groupsIn = (node: GridNode): string[] =>
  isLeaf(node) ? [(node.data as { id: string }).id] : childrenOf(node).flatMap(groupsIn)

/** Una rama y si apila sus hijos (`stacks`). */
interface Branch {
  node: GridNode
  stacks: boolean
}

function branchesOf(layout: SerializedDockview): Branch[] {
  const walk = (node: GridNode, stacks: boolean): Branch[] =>
    isLeaf(node) ? [] : [{ node, stacks }, ...childrenOf(node).flatMap((kid) => walk(kid, !stacks))]
  return walk(layout.grid.root, layout.grid.orientation === 'VERTICAL')
}

const total = (sizes: readonly number[]) => sizes.reduce((sum, size) => sum + size, 0)
const sizeOf = (node: GridNode) => node.size ?? 0

/** Qué hijo de `old` era cada uno de `kids`: el que está entero en él. Lo que se fue puede estar dentro de
 *  uno que sigue (Trades, llevado bajo Run); de los dos, el de arriba o a la izquierda. Null si alguno
 *  no era ninguno. */
function whichWere(old: readonly GridNode[], kids: readonly GridNode[]): number[] | null {
  const were: number[] = []
  for (const kid of kids) {
    const groups = groupsIn(kid)
    const at = old
      .map((o, i) => ({ i, first: groups.indexOf(groupsIn(o)[0]), of: groupsIn(o) }))
      .filter(({ i, of }) => i > (were.at(-1) ?? -1) && of.every((g) => groups.includes(g)))
      .toSorted((x, y) => x.first - y.first)[0]
    if (!at) return null
    were.push(at.i)
  }
  return were
}

/** Los tamaños de los hijos de `old` que siguen (`were`) en `room` px: los de antes, y los que tenían al
 *  lado algo que se fue, con su sitio, en proporción a lo que miden. Null si no caben. */
function withoutGone(
  old: readonly GridNode[],
  were: readonly number[],
  room: number,
): number[] | null {
  const sizes = were.map((i) => sizeOf(old[i]))
  if (were.length === old.length) return sizes
  const gone = (i: number) => i >= 0 && i < old.length && !were.includes(i)
  const beside = were.map((i) => gone(i - 1) || gone(i + 1))
  const freed = room - total(sizes)
  const share = total(sizes.filter((_, k) => beside[k]))
  if (freed < 0 || share <= 0) return null
  return sizes.map((size, k) => size + (beside[k] ? (freed * size) / share : 0))
}

/** Los hijos de la rama `now` con su sitio, si es `before` sin algún grupo suyo; null si no. En una
 *  columna del pliegue (`rows`), cada uno con lo de antes. */
function filled(before: Branch, now: Branch, rows: boolean): GridNode[] | null {
  if (before.stacks !== now.stacks) return null
  const [old, kids] = [childrenOf(before.node), childrenOf(now.node)]
  const were = whichWere(old, kids)
  if (!were || were.length === old.length) return null
  const sizes = rows
    ? were.map((i) => sizeOf(old[i]))
    : withoutGone(old, were, total(kids.map(sizeOf)))
  return sizes && kids.map((kid, k) => ({ ...kid, size: sizes[k] }))
}

/** Dónde se ha soltado un panel en el borde de toda la zona: su grupo, el primero o el último de la raíz. */
export type Arrival = 'first' | 'last'

/** Si en `now` hay algún grupo que no estaba en `before`. */
export function hasNewGroup(before: SerializedDockview, now: SerializedDockview): boolean {
  const known = new Set(groupsIn(before.grid.root))
  return groupsIn(now.grid.root).some((group) => !known.has(group))
}

/** Los hijos de la raíz `now`, a la que ha llegado un grupo por un extremo (`arrival`): se lleva la mitad
 *  del de al lado, como al soltarlo junto a él, y los demás se quedan como en `before`. En filas, con el
 *  alto que le da dockview: ninguna le hace sitio, la página crece. Si el que llega es el que ya estaba
 *  ahí, solo en su grupo, todos como estaban. Null si la raíz es otra. */
function received(before: Branch, now: Branch, arrival: Arrival, gap: number): GridNode[] | null {
  if (before.stacks !== now.stacks) return null
  const [old, kids] = [childrenOf(before.node), childrenOf(now.node)]
  const at = arrival === 'first' ? 0 : kids.length - 1
  const were = whichWere(old, kids.toSpliced(at, 1))
  if (!were?.length) return null
  const end = arrival === 'first' ? 0 : old.length - 1
  if (were.length === old.length - 1 && !were.includes(end))
    return kids.map((kid, k) => ({ ...kid, size: sizeOf(old[k]) }))
  if (now.stacks) {
    const sizes = were.map((i) => sizeOf(old[i])).toSpliced(at, 0, sizeOf(kids[at]))
    return kids.map((kid, k) => ({ ...kid, size: sizes[k] }))
  }
  // Sin él habría un hueco menos.
  const sizes = withoutGone(old, were, total(kids.map(sizeOf)) + gap)
  if (!sizes) return null
  const beside = arrival === 'first' ? 0 : sizes.length - 1
  const half = (sizes[beside] - gap) / 2
  const split = sizes.with(beside, half).toSpliced(at, 0, half)
  return kids.map((kid, k) => ({ ...kid, size: split[k] }))
}

/** La disposición `now`, a la que le falta algún grupo de `before` (se cerró, o se llevó a otro sitio), con
 *  su hueco solo para los que tenía al lado; los demás, como estaban. En una columna del pliegue, todos
 *  como estaban: lo de debajo va en px, y la página se acorta. Con `arrival`, si un panel se soltó en el
 *  borde de toda la zona, le hace sitio solo el de al lado (`received`). `gap`, el hueco. `now`, tal cual,
 *  si no cambió nada de eso o la ventana es otra. */
export function fillingGaps(
  before: SerializedDockview,
  now: SerializedDockview,
  gap: number,
  arrival?: Arrival | null,
): SerializedDockview {
  if (before.grid.width !== now.grid.width) return now
  const branches = branchesOf(before)
  /** Una rama, por su dirección y los grupos de cada hijo. */
  const key = (node: GridNode, stacks: boolean) =>
    `${stacks} ${childrenOf(node)
      .map((kid) => groupsIn(kid).join('+'))
      .join(' ')}`
  const sizes = new Map(
    branches.map(({ node, stacks }) => [
      key(node, stacks),
      childrenOf(node).map((kid) => kid.size ?? 0),
    ]),
  )
  let changed = false
  const walk = (node: GridNode, stacks: boolean, depth: number): GridNode => {
    if (isLeaf(node)) return node
    const rows = stacks && depth < 2
    const branch = { node, stacks }
    const placed =
      arrival && depth === 0
        ? received(branches[0], branch, arrival, gap)
        : branches.reduce<GridNode[] | null>((kids, old) => kids ?? filled(old, branch, rows), null)
    if (placed) {
      changed = true
      return { ...node, data: placed.map((kid) => walk(kid, !stacks, depth + 1)) } as GridNode
    }
    // Dentro de las demás, las partes de antes: al igualar las de fuera, dockview las apretó. Las filas de
    // una columna del pliegue van en px, y nadie las ha tocado.
    const kids = childrenOf(node)
    const old = rows ? undefined : sizes.get(key(node, stacks))
    return {
      ...node,
      data: kids.map((kid, i) => ({
        ...walk(kid, !stacks, depth + 1),
        size: old ? old[i] : kid.size,
      })),
    } as GridNode
  }
  const root = walk(now.grid.root, now.grid.orientation === 'VERTICAL', 0)
  return changed ? { ...now, grid: { ...now.grid, root } } : now
}
