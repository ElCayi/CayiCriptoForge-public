// El leader: Espacio con el ratón sobre un gráfico abre una tira
// abajo, como which-key de Neovim, con las teclas del menú (LEADER, keys.ts) por grupos. Una tecla
// de grupo entra en él; una de atajo lo hace y cierra el menú; Esc retrocede un paso (R5) y un clic
// en cualquier sitio lo cierra. Mientras está abierto, una etiqueta en la esquina de abajo a la
// derecha del gráfico dice en qué menú se está (R6), como el `-- INSERT --` de Neovim: en la
// equity, delante de su LOG y AUTO; en un gráfico de la sección Chart, que ya no tiene tira de
// botones (MC-3), sobre su eje de tiempo, como FREE, y a su izquierda si FREE se ve. Si la tira del
// menú tapa esa esquina (un gráfico que llega abajo de la ventana), la etiqueta va justo encima de
// ella, en el borde derecho del gráfico. Al cerrarse sin un clic, devuelve el foco a donde
// estaba.
//
// Por qué una casilla invisible: El panel convive con Vimium, que se come las letras sueltas (y `?`) salvo con
// el foco en un campo de texto, donde las deja pasar a la página (su mode_insert.js). Al abrirse,
// el menú enfoca una casilla suya, dentro de la tira pero con opacidad 0, y así las teclas que
// siguen le llegan aunque Vimium esté activo. Lo que se pulsa no se escribe (keydown con
// preventDefault). Pero Vimium, con el foco en un campo, se queda el Esc: no llega a la página,
// sino que quita el foco a la casilla. Por eso perder el foco sin un clic de por medio cuenta como
// Esc (retrocede y lo recupera), y con un clic, o al salir de la ventana, cierra.

import { k, keyLabels, keyText, LEADER, type LeaderItem, type ShortcutName } from './keys'

/** Dónde se está en el menú: las teclas de grupo pulsadas, o null si está cerrado. */
export type LeaderPath = readonly string[] | null

/** Las entradas del menú en `path`; `menu`, el del leader salvo en las pruebas. */
export function leaderItems(
  path: readonly string[],
  menu: readonly LeaderItem[] = LEADER,
): readonly LeaderItem[] {
  let items = menu
  for (const key of path) items = items.find((i) => i.key === key)?.items ?? []
  return items
}

/** Lo que hace la tecla `key` (`e.key`) con el menú en `path`: adónde va (null, cerrado) y el
 *  atajo que hay que hacer, si lo hay. Esc retrocede un paso (R5); una tecla que no está, nada.
 *  `menu`, el del leader salvo en las pruebas. */
export function leaderStep(
  path: readonly string[],
  key: string,
  menu: readonly LeaderItem[] = LEADER,
): { path: LeaderPath; run?: ShortcutName } {
  if (key === 'Escape') return { path: path.length ? path.slice(0, -1) : null }
  for (const item of leaderItems(path, menu)) {
    if (item.key === key && item.items) return { path: [...path, key] }
    if (item.key === key && item.name) return { path: null, run: item.name }
    if (item.variant?.key === key) return { path: null, run: item.variant.name }
  }
  return { path }
}

/** Cómo se escribe una tecla del menú: el − de verdad para el -. */
const shown = (key: string) => (key === '-' ? '−' : key)

/** El título de un menú: 'Space ▸' o 'Space v ▸ view'. */
function title(path: readonly string[]): string {
  let label = ''
  let items = LEADER
  for (const key of path) {
    const group = items.find((i) => i.key === key)
    label = group?.label ?? ''
    items = group?.items ?? []
  }
  return `${keyText(k('leader'))} ${path.map(shown).join(' ')}${path.length ? ' ' : ''}▸${
    label ? ` ${label}` : ''
  }`
}

/** Un elemento con su clase y su texto. */
function el(tag: string, className: string, text = ''): HTMLElement {
  const e = document.createElement(tag)
  e.className = className
  e.textContent = text
  return e
}

/** Una entrada de la tira: su tecla (y la de su variante), qué hace y su atajo directo, si lo
 *  tiene ('Alt+L'). Los reservados, tenues y con "soon". */
function itemRow(item: LeaderItem, reserved: (name: ShortcutName) => boolean): HTMLElement {
  const row = el('div', 'leader-item')
  const keys = el('span', 'leader-keys')
  keys.append(el('kbd', '', shown(item.key)))
  if (item.variant) keys.append(' ', el('kbd', '', item.variant.key))
  const label = item.items
    ? `+${item.label}…`
    : item.variant
      ? `${item.label} / ${item.variant.label}`
      : item.label
  row.append(keys, el('span', 'leader-label', label))
  const direct = item.name ? keyLabels(item.name).find((l) => l.startsWith('Alt+')) : undefined
  if (direct) row.append(el('span', 'leader-direct', direct))
  if (item.name && reserved(item.name)) {
    row.classList.add('reserved')
    row.append(el('span', 'leader-direct', 'soon'))
  }
  return row
}

export interface Leader {
  /** Abre el menú sobre `host`, el contenedor del gráfico que tiene el ratón. */
  open(host: HTMLElement): void
  isOpen(): boolean
  /** Atiende una tecla con el menú abierto (keys.ts, bindShortcuts); false si no es suya. */
  key(e: KeyboardEvent): boolean
}

/** Crea el leader, cerrado. `run` hace el atajo elegido; `reserved` dice si uno aún no hace nada
 *  (se enseña tenue y, elegido, solo cierra el menú). */
export function createLeader(
  run: (name: ShortcutName) => void,
  reserved: (name: ShortcutName) => boolean,
): Leader {
  const strip = el('div', 'leader')
  strip.hidden = true
  strip.setAttribute('role', 'dialog')
  strip.setAttribute('aria-label', 'Shortcut menu')
  const input = document.createElement('input')
  input.className = 'leader-input'
  input.type = 'text'
  // Sigue siendo un campo para Vimium (su isEditable no mira readOnly), y no escribe.
  input.readOnly = true
  input.tabIndex = -1
  input.autocomplete = 'off'
  input.setAttribute('aria-label', 'Shortcut menu: type a key')
  const header = el('div', 'leader-header')
  const grid = el('div', 'leader-grid')
  strip.append(input, header, grid)
  document.body.append(strip)
  const mode = el('div', 'leader-mode')

  let path: LeaderPath = null
  /** El contenedor del gráfico sobre el que se abrió, para la etiqueta del modo. */
  let host: HTMLElement = document.body
  /** Lo que tenía el foco al abrirse, para devolvérselo. */
  let previous: HTMLElement | null = null
  /** Cuándo fue el último clic: si el foco se va justo después, fue el clic, no Vimium. */
  let pointerAt = Number.NEGATIVE_INFINITY

  const paint = (at: readonly string[]) => {
    header.replaceChildren(
      el('span', 'leader-title', title(at)),
      el('span', 'leader-hint', at.length ? 'Esc: back · click: close' : 'Esc or click: close'),
    )
    const items = leaderItems(at)
    if (items.some((i) => i.variant))
      header.append(el('span', 'leader-hint', 'UPPERCASE = variant'))
    grid.replaceChildren(...items.map((i) => itemRow(i, reserved)))
    mode.textContent = `${title(at)} · Esc`
    place()
  }
  /** Pone la etiqueta del modo en la esquina de abajo a la derecha del gráfico: delante de LOG y
   *  AUTO si tiene su tira (la equity) o, en la sección Chart, sobre el eje de tiempo y a la
   *  izquierda de FREE si se ve. Si la tira del menú tapa esa esquina, encima de ella, en el borde
   *  derecho del gráfico (D3 de revisor-22). */
  const place = () => {
    const bar = host.querySelector('.scale-buttons')
    mode.classList.remove('floating', 'corner')
    mode.style.right = mode.style.bottom = ''
    if (bar) bar.prepend(mode)
    else {
      mode.classList.add('corner')
      const free = host.querySelector<HTMLElement>('.chart-free')
      if (free?.checkVisibility()) mode.style.right = `${free.offsetWidth + 8}px`
      host.append(mode)
    }
    const top = strip.getBoundingClientRect().top
    const corner = (bar ?? host).getBoundingClientRect()
    if (corner.bottom <= top) return
    mode.classList.remove('corner')
    mode.classList.add('floating')
    mode.style.right = `${innerWidth - corner.right + 4}px`
    mode.style.bottom = `${innerHeight - top + 4}px`
    document.body.append(mode)
  }
  /** Lo cierra; con `restore`, devuelve el foco a lo que lo tenía al abrirse (no tras un clic, que
   *  ya lo puso donde quería). */
  const close = (restore: boolean) => {
    path = null
    strip.hidden = true
    mode.remove()
    if (document.activeElement === input) input.blur()
    if (restore && previous?.isConnected) previous.focus({ preventScroll: true })
    previous = null
  }
  const go = (next: LeaderPath) => {
    if (next === null) return close(true)
    path = next
    paint(next)
  }

  window.addEventListener(
    'pointerdown',
    () => {
      pointerAt = performance.now()
      if (path) close(false)
    },
    true,
  )
  // La etiqueta encima de la tira va con `fixed`: al bajar la página, a su sitio otra vez (vuelve
  // junto a LOG y AUTO si la tira ya no tapa esa esquina).
  document.addEventListener('scroll', () => path && place(), { passive: true })
  input.addEventListener('blur', () => {
    if (!path) return
    // Sin clic (Vimium se quedó el Esc, o Tab), un paso atrás; con clic, o fuera de la ventana,
    // cerrado. El foco se recupera tras el blur: dentro de él, focus() no siempre vale.
    if (performance.now() - pointerAt < 500) return close(false)
    setTimeout(() => {
      if (!document.hasFocus()) return close(false)
      go(leaderStep(path ?? [], 'Escape').path)
      if (path) input.focus({ preventScroll: true })
    })
  })

  return {
    open: (on) => {
      host = on
      // El botón al que la trampa del foco acaba de quitárselo ya no lo tiene (keys.ts).
      const active = document.activeElement
      previous = active instanceof HTMLElement && active !== document.body ? active : null
      strip.hidden = false
      go([])
      input.focus({ preventScroll: true })
    },
    isOpen: () => path !== null,
    key: (e) => {
      if (!path) return false
      if (e.altKey || e.ctrlKey || e.metaKey) {
        close(true)
        return false
      }
      e.preventDefault()
      e.stopPropagation()
      if (e.repeat || ['Shift', 'CapsLock', 'Dead'].includes(e.key)) return true
      if (e.code === 'Space') {
        close(true)
        return true
      }
      const step = leaderStep(path, e.key)
      go(step.path)
      if (step.run && !reserved(step.run)) run(step.run)
      return true
    },
  }
}
