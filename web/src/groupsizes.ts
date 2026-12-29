// Lo que se le pide a dockview para que cada grupo mida lo que le toca: los tamaños de una disposición
// (`setSizes`) y, mientras se arrastra un borde, que no cambien los que no lo tocan (`holdOthers`). Las
// cuentas, en pageheight.ts y sashes.ts; cuándo se hace, workspace.ts. Aparte para las pruebas, que lo
// pasan con la rejilla de dockview de verdad (gridshapes.test.mjs).

import { getGridLocation, type SerializedDockview } from 'dockview-core'
import { givenSizes, resizes, withGaps } from './pageheight'
import { limitsAt } from './sashes'

/** Un grupo de dockview: sus límites y cómo se le cambian. */
export interface SizedGroup {
  readonly minimumWidth: number
  readonly maximumWidth: number
  readonly minimumHeight: number
  readonly maximumHeight: number
  readonly api: {
    setSize(size: { width?: number; height?: number }): void
    setConstraints(limits: {
      minimumWidth?: number
      maximumWidth?: number
      minimumHeight?: number
      maximumHeight?: number
    }): void
  }
}

/** La rejilla de dockview: su disposición de ahora y sus grupos. */
export interface Grid {
  layout(): SerializedDockview
  group(id: string): SizedGroup | undefined
}

/** Los límites de unos grupos en una dirección (altos, si `stacked`). */
interface Limits {
  group: SizedGroup
  minimum: number
  maximum: number
}

const limitsOf = (group: SizedGroup, stacked: boolean): Limits =>
  stacked
    ? { group, minimum: group.minimumHeight, maximum: group.maximumHeight }
    : { group, minimum: group.minimumWidth, maximum: group.maximumWidth }

const setLimits = (stacked: boolean, { group, minimum, maximum }: Limits) =>
  group.api.setConstraints(
    stacked
      ? { minimumHeight: minimum, maximumHeight: maximum }
      : { minimumWidth: minimum, maximumWidth: maximum },
  )

/** Devuelve sus límites a los grupos de `before`: a todos el máximo y luego el mínimo, primero a los que
 *  se les baja. dockview recoloca con cada uno: un máximo que siga puesto, con el mínimo de otro ya
 *  quitado, encoge su columna; y un mínimo que sube con los de al lado aún fijos, la agranda. */
const restoreLimits = (stacked: boolean, before: readonly Limits[]) => {
  for (const { group, maximum } of before)
    group.api.setConstraints(stacked ? { maximumHeight: maximum } : { maximumWidth: maximum })
  const rise = ({ group, minimum }: Limits) => minimum - limitsOf(group, stacked).minimum
  for (const { group, minimum } of before.toSorted((a, b) => rise(a) - rise(b)))
    group.api.setConstraints(stacked ? { minimumHeight: minimum } : { minimumWidth: minimum })
}

/** Pone cada fila en el alto que lleva en `layout` (`stacked`), o cada columna en su ancho, en una zona
 *  de `width` de ancho y con `gap` de hueco: dockview los reparte todos en proporción al cambiar el de
 *  la zona, y por igual al quitar un grupo. */
export function setSizes(
  grid: Grid,
  layout: SerializedDockview,
  stacked: boolean,
  width: number,
  gap: number,
): void {
  for (const { groups, rest } of resizes(withGaps(layout, width, gap), stacked)) {
    const now = givenSizes(grid.layout(), gap, stacked)
    if (groups.every(({ group, size }) => now.get(group) === size)) continue
    const found = groups.flatMap(({ group: id, size }) => {
      const group = grid.group(id)
      return group ? [{ group, size }] : []
    })
    if (found.length === 1) {
      const [{ group, size }] = found
      group.api.setSize(stacked ? { height: size } : { width: size })
      continue
    }
    // Ninguno llena la fila él solo: con su tamaño fijo, los de una columna suman el de ella.
    const before = found.map(({ group }) => limitsOf(group, stacked))
    for (const [i, { group, size }] of found.entries()) {
      const fixed = size + (i === found.length - 1 ? rest : 0)
      setLimits(stacked, { group, minimum: fixed, maximum: fixed })
    }
    restoreLimits(stacked, before)
  }
}

/** Al coger el borde `index` de la rama que está en `path`: deja fijos los grupos que no lo tocan
 *  (`limitsAt`). `release` les devuelve sus límites; `stacked`, si son altos. */
export function holdOthers(
  grid: Grid,
  path: readonly number[],
  index: number,
  gap: number,
): { stacked: boolean; release: () => void } {
  const least = (id: string, high: boolean) => {
    const group = grid.group(id)
    return group ? limitsOf(group, high).minimum : 0
  }
  const { stacked, limits } = limitsAt(grid.layout(), path, index, gap, least)
  const held = limits.flatMap(({ group: id, minimum, maximum }) => {
    const group = grid.group(id)
    if (!group) return []
    const before = limitsOf(group, stacked)
    return [{ id, before, now: { group, minimum, maximum: maximum ?? before.maximum } }]
  })
  for (const { now } of held) setLimits(stacked, now)
  return {
    stacked,
    // Uno cerrado entre medias ya no está.
    release: () =>
      restoreLimits(
        stacked,
        held.flatMap(({ id, before }) => (grid.group(id) === before.group ? [before] : [])),
      ),
  }
}

/** Los bordes de una rejilla mientras se arrastran (`holdWhileDragged`). */
export interface Borders {
  /** Si hay uno cogido que mueve altos. */
  stacked(): boolean
  /** Les devuelve ya sus límites a los que estaban fijos: algo va a repartir los tamaños. */
  release(): void
}

/** Hace que, al arrastrar un borde de `grid`, la primera rejilla de `container`, no cambien los que no lo
 *  tocan (`holdOthers`), desde que se coge hasta que se suelta. `ready`, si se puede ahora. */
export function holdWhileDragged(
  container: HTMLElement,
  grid: Grid,
  gap: number,
  ready: () => boolean,
): Borders {
  let held: ReturnType<typeof holdOthers> | null = null
  const release = () => {
    const now = held
    held = null
    now?.release()
  }
  container.addEventListener(
    'pointerdown',
    (e) => {
      const sash = e.target instanceof Element ? e.target.closest<HTMLElement>('.dv-sash') : null
      if (!sash) return
      release()
      const branch = sash.closest<HTMLElement>('.dv-branch-node')
      // Ni los de otra rejilla que lleve dentro: la de los gráficos de la sección Chart, que tiene los
      // suyos (chartsection.ts), o la de una ventanita flotante.
      const own = sash.closest('.dv-grid-view') === container.querySelector('.dv-grid-view')
      if (!branch || !own || !sash.parentElement || !ready()) return
      const index = [...sash.parentElement.children].indexOf(sash)
      held = holdOthers(grid, getGridLocation(branch), index, gap)
    },
    true,
  )
  // Con lo que dockview da por soltado el borde (Esc no: sigue cogido), antes que él y sin que nadie lo pare.
  for (const type of ['pointerup', 'pointercancel', 'contextmenu'])
    addEventListener(type, release, true)
  // Si se soltó sin que la página se enterara (otra ventana delante), dockview seguiría arrastrando.
  addEventListener(
    'pointermove',
    (e) => {
      if (held && e.buttons === 0) document.dispatchEvent(new PointerEvent('pointercancel'))
    },
    true,
  )
  return { stacked: () => held?.stacked ?? false, release }
}
