// La ventanita que abre un control de la leyenda o de la fila de la sección (los ajustes de un
// indicador, centrados; la lista de "ƒx Indicators", pegada a su control): una sola a la vez, en
// `document.body` para que no la recorte su panel. Al abrirse, el foco va a ella y no a su primer
// campo: así las flechas y las Alt+tecla siguen siendo del panel hasta que se
// entra en un campo, con Tab o con el ratón. Mientras está abierta, Tab y Shift+Tab no salen de
// ella, como en un modal. Se cierra con Esc (y el foco vuelve a su control), con un clic fuera, al
// bajar la página (la pegada a su control), con su control otra vez, al quitar u ocultar el gráfico
// de su control (closePopoverIn, closePopoverIfHidden) y al irse la página.

import { hideHelp } from './help'

/** Cómo se abre: a qué control va, con qué dentro y dónde. */
export interface PopoverOptions {
  /** El control que la abre: a él vuelve el foco con Esc y, sin `centered`, va debajo de él. */
  anchor: HTMLElement
  /** Debajo de qué va si su control no se ve (Multi Chart, con Chart maximizado); si no, de él. */
  at?: HTMLElement
  /** A dónde va el foco si, al cerrarla, su control ya no se ve. */
  otherwise?: HTMLElement
  /** Su nombre, para quien no la ve: 'EMA settings'. */
  label: string
  content: HTMLElement[]
  /** En el centro de la ventana, y no junto a su control. */
  centered?: boolean
  /** Una clase más, para su estilo ('settings'). */
  className?: string
  /** Al cerrarse, por lo que sea. */
  onClose?(): void
}

const MARGIN = 6

let open: {
  element: HTMLElement
  anchor: HTMLElement
  at?: HTMLElement
  otherwise?: HTMLElement
  centered: boolean
  onClose?(): void
} | null = null

/** Si crece (el ? de unos ajustes despliega su explicación) y se sale de la ventana, se mueve lo
 *  justo para caber: sin moverse si cabe, para que el ? no se vaya de debajo del ratón. */
const grown = new ResizeObserver(() => {
  if (!open) return
  const { element } = open
  const { left, top, width, height } = element.getBoundingClientRect()
  const x = Math.max(MARGIN, Math.min(left, innerWidth - width - MARGIN))
  const y = Math.max(MARGIN, Math.min(top, innerHeight - height - MARGIN))
  if (x !== left) element.style.left = `${x}px`
  if (y !== top) element.style.top = `${y}px`
})

/** Si la que está abierta es la de `anchor`. */
const popoverOf = (anchor: HTMLElement) => open?.anchor === anchor

/** La abre (cerrando la que hubiera); si ya era la de su control, la cierra. */
export function togglePopover(o: PopoverOptions) {
  if (popoverOf(o.anchor)) return closePopover()
  closePopover()
  const element = document.createElement('div')
  element.className = o.className ? `study-popup ${o.className}` : 'study-popup'
  element.setAttribute('role', 'dialog')
  element.setAttribute('aria-label', o.label)
  element.tabIndex = -1
  element.append(...o.content)
  document.body.append(element)
  open = { element, ...o, centered: !!o.centered }
  o.anchor.setAttribute('aria-expanded', 'true')
  hideHelp()
  place(element, o)
  grown.observe(element)
  element.focus()
}

/** La cierra, si hay una; con `focus`, el foco vuelve a su control. */
export function closePopover(focus = false) {
  if (!open) return
  const { element, anchor, otherwise, onClose } = open
  open = null
  grown.disconnect()
  element.remove()
  anchor.setAttribute('aria-expanded', 'false')
  if (focus) (anchor.checkVisibility() ? anchor : otherwise)?.focus()
  onClose?.()
}

/** La cierra si su control está en `container`: al quitar un gráfico, que no quede colgando. */
export function closePopoverIn(container: HTMLElement) {
  if (open && container.contains(open.anchor)) closePopover()
}

/** La cierra si su control (o lo que tiene encima, `at`) ya no se ve: su gráfico se cerró sin destruirse (el principal, con
 *  Alt+W, Alt+1 o la ✕ de su pestaña) o quedó detrás de otra pestaña. Tras cada cambio de la
 *  disposición. */
export function closePopoverIfHidden() {
  if (open && !(open.at ?? open.anchor).checkVisibility()) closePopover()
}

/** Las flechas en un menú de la ventanita (el "+" de una tira de pestañas, Multi Chart): `rows`, sus
 *  botones por filas. ↑ y ↓ cambian de fila (al botón de la misma columna, o al último si la fila
 *  es más corta) y ← y →, de botón en la fila, sin dar la vuelta; Intro pulsa el que tiene el foco,
 *  como cualquier botón, y Esc cierra la ventanita (arriba). Va con `role="menu"`: así los atajos
 *  de las flechas (keys.ts, isField) no se las quitan con el ratón sobre un gráfico. Al abrirse, el
 *  foco va a `first` (el resaltado o el primero). */
export function menuKeys(menu: HTMLElement, rows: HTMLElement[][], first?: HTMLElement) {
  menu.setAttribute('role', 'menu')
  for (const b of rows.flat()) b.setAttribute('role', 'menuitem')
  menu.addEventListener('keydown', (e) => {
    const steps: Record<string, [number, number]> = {
      ArrowUp: [-1, 0],
      ArrowDown: [1, 0],
      ArrowLeft: [0, -1],
      ArrowRight: [0, 1],
    }
    const step = steps[e.key]
    if (!step) return
    e.preventDefault()
    const at = rows.findIndex((row) => row.includes(document.activeElement as HTMLElement))
    if (at < 0) return rows[0]?.[0]?.focus()
    const column = rows[at].indexOf(document.activeElement as HTMLElement)
    const row = rows[Math.max(0, Math.min(rows.length - 1, at + step[0]))]
    row[Math.max(0, Math.min(row.length - 1, column + step[1]))]?.focus()
  })
  requestAnimationFrame(() => (first ?? rows[0]?.[0])?.focus())
}

/** Centrada o debajo de su control, sin salirse de la ventana; si abajo no cabe, encima. */
function place(element: HTMLElement, o: PopoverOptions) {
  const { width, height } = element.getBoundingClientRect()
  if (o.centered) {
    element.style.left = `${Math.max(MARGIN, (innerWidth - width) / 2)}px`
    element.style.top = `${Math.max(MARGIN, (innerHeight - height) / 3)}px`
    return
  }
  const at = (o.at ?? o.anchor).getBoundingClientRect()
  const below = at.bottom + 4
  const top = below + height <= innerHeight - MARGIN ? below : at.top - height - 4
  element.style.left = `${Math.max(MARGIN, Math.min(at.left, innerWidth - width - MARGIN))}px`
  element.style.top = `${Math.max(MARGIN, top)}px`
}

/** Lo que recibe el foco con Tab dentro de `element`, en su orden: lo que se ve (la explicación
 *  plegada tras el ?, no) y no está desactivado. */
function focusables(element: HTMLElement): HTMLElement[] {
  return [...element.querySelectorAll<HTMLElement>('button, input, [tabindex]')].filter(
    (el) => el.tabIndex >= 0 && !el.matches(':disabled') && el.checkVisibility(),
  )
}

/** Tab, del último de la ventanita al primero, y Shift+Tab, del primero al último: sin salir de
 *  ella. Desde la ventanita misma (al abrirse, o tras un clic en su título) o desde fuera, entra:
 *  Tab, en su primer campo (unos ajustes, en su primer número y no en el ? de delante; la lista
 *  de "ƒx Indicators", en su primer indicador); Shift+Tab, en lo último. */
function keepTab(e: KeyboardEvent, element: HTMLElement) {
  const items = focusables(element)
  const at = items.indexOf(document.activeElement as HTMLElement)
  if (!items.length || (at >= 0 && at !== (e.shiftKey ? 0 : items.length - 1))) return
  e.preventDefault()
  const entering = at < 0 && !e.shiftKey
  const first = (entering && element.querySelector<HTMLElement>('input')) || items[0]
  ;(e.shiftKey ? items.at(-1) : first)?.focus()
}

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') closePopover(true)
  else if (e.key === 'Tab' && open) keepTab(e, open.element)
})
document.addEventListener('pointerdown', (e) => {
  const target = e.target as Node
  // Su control la cierra con su propio clic.
  if (open && !open.element.contains(target) && !open.anchor.contains(target)) closePopover()
})
// Al bajar la página, la pegada a su control se quedaría flotando lejos de él (va con `fixed`): se
// cierra, como la ayuda (help.ts). La centrada se queda donde está.
document.addEventListener('scroll', (e) => {
  if (open && !open.centered && e.target === document) closePopover()
})
// Al recargar o cerrar la pestaña, como Cancel: lo no confirmado de unos ajustes ya está en
// localStorage (se ve al momento) y, si no se deshace aquí, se quedaría guardado sin OK.
addEventListener('pagehide', () => closePopover())
