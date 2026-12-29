// La lista de los indicadores que ceden cuando la leyenda abierta no tiene sitio para sus filas: "› 6
// indicators" parecía un desplegable y no lo era, y sin sus filas no había otra forma de llegar a sus
// ajustes. Cada uno con su nombre y sus 👁 ⚙ ✕, los mismos de su fila. Es una ventanita (popover.ts): el
// foco, Tab, Esc y no salirse de la ventana son los de todas. Se pone al día al ocultar o quitar uno,
// sin cerrarse, y se cierra al quitar el último.

import { closePopover, togglePopover } from './popover'
import type { StudyId } from './studies'

/** Un indicador de la lista. */
export interface ListedStudy {
  id: StudyId
  hidden: boolean
}

/** Su fila en la lista, y cómo se le dice si está oculto. */
export interface ListedRow {
  element: HTMLElement
  show(hidden: boolean): void
}

export interface LegendList {
  /** La abre, colgada de `anchor`, o la cierra; `otherwise`, a dónde va el foco si, al cerrarla o al
   *  cerrar los ajustes de uno, `anchor` ya no se ve. */
  toggle(anchor: HTMLElement, otherwise: HTMLElement): void
  /** Los que hay ahora, en su orden. */
  set(studies: readonly ListedStudy[]): void
  /** La cierra, si está abierta; el foco vuelve a su botón. */
  close(): void
}

/** Crea la de una leyenda, vacía y cerrada; `make` hace la fila de un indicador, en la lista colgada de
 *  `anchor` (y `otherwise`, como en toggle). */
export function createLegendList(
  make: (id: StudyId, anchor: HTMLElement, otherwise: HTMLElement) => ListedRow,
): LegendList {
  let studies: readonly ListedStudy[] = []
  let open: {
    anchor: HTMLElement
    otherwise: HTMLElement
    element: HTMLElement
    rows: Map<StudyId, ListedRow>
  } | null = null
  const fill = () => {
    if (!open) return
    if (!studies.length) return closePopover(true)
    const { anchor, otherwise, element, rows } = open
    const focused = [...element.children].findIndex((r) => r.contains(document.activeElement))
    for (const [id, row] of rows)
      if (!studies.some((s) => s.id === id)) {
        row.element.remove()
        rows.delete(id)
      }
    const wanted = studies.map(({ id, hidden }) => {
      const row = rows.get(id) ?? make(id, anchor, otherwise)
      rows.set(id, row)
      row.show(hidden)
      return row.element
    })
    if (wanted.some((e, k) => element.children[k] !== e)) element.replaceChildren(...wanted)
    // Quitar uno se lleva su ✕ con el foco dentro: pasa al último control del que queda en su sitio.
    if (focused >= 0 && !element.contains(document.activeElement))
      [...wanted[Math.min(focused, wanted.length - 1)].querySelectorAll('button')].at(-1)?.focus()
  }
  return {
    toggle: (anchor, otherwise) => {
      if (open) return closePopover()
      const element = document.createElement('div')
      element.className = 'legend-list'
      const mine = { anchor, otherwise, element, rows: new Map() }
      open = mine
      fill()
      const close = () => {
        if (open === mine) open = null
      }
      togglePopover({
        anchor,
        otherwise,
        label: 'Indicators of this legend',
        content: [element],
        onClose: close,
      })
      // Con los ajustes de uno abiertos, que cuelgan del mismo botón, este clic solo los cierra.
      if (!element.isConnected) close()
    },
    set: (next) => {
      studies = next
      fill()
    },
    close: () => {
      if (open) closePopover(true)
    },
  }
}
