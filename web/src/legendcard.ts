// La ficha de los avisos de una leyenda: las notas de la vela, enteras y una por línea, que en la
// leyenda van en una sola línea con … o solo en la señal del pie (legendshell.ts). Sale al pasar el
// ratón por esa línea o por la señal, o con el foco del teclado en ella. No recibe el ratón: nada de lo
// que haya debajo se pierde por ella. En `document.body`, para que su panel no la recorte.

import type { LegendNote } from './legendnotes'

/** Lo que deja entre ella y el borde de la ventana, y bajo lo que la saca, en píxeles. */
const MARGIN = 6

/** La ficha de una leyenda. */
export interface LegendCard {
  /** El id de su elemento, para `aria-describedby`. */
  readonly id: string
  /** Lo que dice. */
  set(notes: readonly Pick<LegendNote, 'text' | 'className'>[]): void
  /** La saca bajo `anchor`; sin nada que decir, no. */
  show(anchor: HTMLElement): void
  /** La quita; con `from`, solo si la sacó él. */
  hide(from?: HTMLElement): void
  dispose(): void
}

/** Crea la de la leyenda del gráfico `id`, sin sacarla. */
export function createLegendCard(id: string): LegendCard {
  const element = document.createElement('div')
  element.className = 'legend-card'
  element.id = `legend-card-${id}`
  element.setAttribute('role', 'tooltip')
  element.hidden = true
  document.body.append(element)
  let anchor: HTMLElement | null = null
  const place = () => {
    if (!anchor) return
    const at = anchor.getBoundingClientRect()
    const { width, height } = element.getBoundingClientRect()
    const below = at.bottom + MARGIN
    const top = below + height <= innerHeight - MARGIN ? below : at.top - height - MARGIN
    element.style.left = `${Math.max(MARGIN, Math.min(at.left, innerWidth - width - MARGIN))}px`
    element.style.top = `${Math.max(MARGIN, top)}px`
  }
  const hide = (from?: HTMLElement) => {
    if (from && from !== anchor) return
    anchor = null
    element.hidden = true
  }
  const moved = (e: Event) => {
    if (e.target === document) hide()
  }
  document.addEventListener('scroll', moved)
  return {
    id: element.id,
    set: (notes) => {
      element.replaceChildren(
        ...notes.map(({ text, className }) => {
          const line = document.createElement('div')
          line.className = className
          line.textContent = text
          return line
        }),
      )
      if (!notes.length) hide()
      else place()
    },
    show: (on) => {
      if (!element.childElementCount) return
      anchor = on
      element.hidden = false
      place()
    },
    hide,
    dispose: () => {
      document.removeEventListener('scroll', moved)
      element.remove()
    },
  }
}
