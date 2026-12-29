// La barra de dibujo (barra-diseno.md §1, Herr-1 = a, Herr-2 = a): una sola para la sección Chart,
// a su izquierda y bajo su fila (MC-0), en `.draw-bar`. Los 6 grupos en el orden de TradingView
// (sin Patterns, Icons ni Zoom in) y, separadas debajo, las utilidades. Cada grupo enseña su última
// herramienta usada (un clic la arma; se recuerda en el navegador) y su ▾ abre la lista con el
// nombre, la Alt+tecla y la tecla del leader. Armar no elige gráfico: el dibujo va al gráfico donde
// se hace el primer clic (la regla del activo). « la pliega y deja una pestaña fina para volver.
//
// En una ventana baja no cabe entera: mide lo que se ve de la sección y sus botones se desplazan por
// dentro (`.draw-bar-scroll`), con « fijo al pie. Las cuentas, en barscroll.ts.
//
// Todo por DOM (iconos SVG, icons.ts): ni `style=` ni `<style>`, que la CSP no deja.

import { el } from '../dom'
import { type Help, setHelp } from '../help'
import { k, keyLabels, leaderPath, type ShortcutName } from '../keys'
import { pref } from '../prefs'
import { barRoom, moreToSee, popupTop, scrollToSee, wheelPixels } from './barscroll'
import type { MagnetMode } from './controller'
import { iconSvg } from './icons'
import { toolOf } from './model'

/** Un grupo de la barra: su nombre (el de TradingView, en la interfaz) y sus herramientas. */
export interface BarGroup {
  id: string
  label: string
  kinds: readonly string[]
}

/** Los 6 grupos, en el orden de la ayuda de TradingView (barra-diseno.md §1). */
export const GROUPS: readonly BarGroup[] = [
  { id: 'cursors', label: 'Cursors', kinds: ['cross'] },
  {
    id: 'lines',
    label: 'Trend line tools',
    kinds: [
      'trend-line',
      'ray',
      'horizontal-line',
      'horizontal-ray',
      'vertical-line',
      'parallel-channel',
    ],
  },
  {
    id: 'fib',
    label: 'Gann and Fibonacci',
    kinds: ['fib-retracement', 'trend-based-fib-extension'],
  },
  {
    id: 'measure',
    label: 'Forecasting and measurement',
    kinds: ['long-position', 'short-position', 'position-forecast', 'date-and-price-range'],
  },
  { id: 'shapes', label: 'Geometric shapes', kinds: ['rectangle', 'path'] },
  { id: 'notes', label: 'Annotation', kinds: ['text', 'pin', 'price-label'] },
]

/** La herramienta que enseña un grupo: la última usada si es suya, si no la primera. */
export function shownKind(group: BarGroup, last: string | undefined): string {
  return last && group.kinds.includes(last) ? last : group.kinds[0]
}

/** Lo que la barra necesita de main.ts y del controlador. */
export interface BarHost {
  /** Arma `kind` (null: la cruz, desarmar). */
  arm(kind: string | null): void
  /** Una utilidad. */
  utility(name: 'ruler' | 'magnet' | 'stay' | 'lockAll' | 'hideAll' | 'deleteAll'): void
  /** Cómo está todo, para pintar los botones encendidos. */
  state(): {
    tool: string | null
    magnet: MagnetMode
    stay: boolean
    locked: boolean
    hidden: boolean
    ruler: boolean
  }
  /** La barra se plegó o se desplegó (la sección vuelve a medir su rejilla). */
  folded(): void
}

/** La barra ya puesta, para que main.ts la tenga al día. */
export interface DrawBar {
  /** Repinta lo encendido (al cambiar la herramienta, el imán…). */
  refresh(): void
  /** Apunta `kind` como la última de su grupo (también si se armó con una tecla). */
  used(kind: string): void
  /** Vuelve a medir lo que le cabe: la sección cambió de sitio o de tamaño. Con la ventana y con la
   *  página lo hace sola. */
  refit(): void
}

/** La última herramienta usada de cada grupo, en el navegador. */
const lastUsed = pref<Record<string, string>>(
  'drawings:lastTools',
  {},
  {
    accept: (v) =>
      typeof v === 'object' && v !== null && !Array.isArray(v)
        ? (v as Record<string, string>)
        : undefined,
  },
)
/** Si la barra está plegada («), en el navegador. */
const foldedPref = pref('drawings:barFolded', false)

/** El nombre de una herramienta o de la cruz. */
const labelOf = (kind: string) => (kind === 'cross' ? 'Cross' : (toolOf(kind)?.label ?? kind))
/** El atajo de una herramienta (la cruz no tiene). */
const shortcutOf = (kind: string): ShortcutName | null => {
  const tool = toolOf(kind)
  return tool ? (`draw.${tool.name}` as ShortcutName) : null
}
/** Sus teclas, para el title y la lista: 'Alt+T · Space d t'. */
function keysOf(name: ShortcutName | null): string {
  if (!name) return 'Esc'
  const alt = keyLabels(name).find((l) => l.startsWith('Alt+'))
  const path = leaderPath(name)
  return [alt, path && `Space ${path}`].filter(Boolean).join(' · ')
}

/** Pone la barra en `host` (`.draw-bar` de la sección). */
export function createDrawBar(host: HTMLElement, o: BarHost): DrawBar {
  host.removeAttribute('aria-hidden')
  host.setAttribute('role', 'toolbar')
  host.setAttribute('aria-label', 'Drawing tools')
  const inner = el('div', 'draw-bar-inner')
  // Lo que se desplaza: todo menos «.
  const scroller = el('div', 'draw-bar-scroll')
  inner.append(scroller)
  const tab = el('button', 'draw-bar-tab')
  tab.append(iconSvg('unfold'))
  tab.title = 'Show the drawing tools'
  tab.addEventListener('click', () => setFolded(false))
  host.append(inner, tab)
  let menu: HTMLElement | null = null
  const groupButtons = new Map<string, HTMLButtonElement>()
  const utilityButtons = new Map<string, HTMLButtonElement>()

  const closeMenu = () => {
    menu?.remove()
    menu = null
  }
  window.addEventListener('pointerdown', (e) => {
    if (menu && !menu.contains(e.target as Node)) closeMenu()
  })
  // Esc la cierra y el foco vuelve a su ▾: abierta, no es de los dibujos (`covered`, keys.ts).
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || !menu) return
    const { group } = menu.dataset
    closeMenu()
    host.querySelector<HTMLElement>(`[data-group="${group}"] .draw-more`)?.focus()
  })

  for (const group of GROUPS) {
    const box = el('div', 'draw-group')
    box.dataset.group = group.id
    const main = el('button', 'draw-tool')
    main.dataset.help = `drawbar:${group.id}`
    main.addEventListener('click', () => {
      const kind = shownKind(group, lastUsed.get()[group.id])
      o.arm(kind === 'cross' ? null : kind)
      if (kind !== 'cross') used(kind)
      refresh()
    })
    box.append(main)
    groupButtons.set(group.id, main)
    if (group.kinds.length > 1) {
      const more = el('button', 'draw-more', '▾')
      more.title = `${group.label}: all its tools`
      more.setAttribute('aria-label', `${group.label}: all its tools`)
      more.addEventListener('click', (e) => {
        e.stopPropagation()
        openMenu(group, box)
      })
      box.append(more)
    }
    scroller.append(box)
  }
  // La ficha de la barra, en su separador: la barra entera no la lleva, para que su borde quede
  // libre (el sitio neutro de la prueba sin cabeza).
  const separator = el('div', 'draw-separator')
  separator.dataset.help = 'drawbar'
  scroller.append(separator)
  const UTILITIES = [
    ['ruler', 'ruler', 'Ruler (not saved)', 'draw.ruler'],
    ['magnet', 'magnet', 'Magnet: weak → strong → off', 'draw.magnet'],
    ['stay', 'stay', 'Stay in drawing mode', 'draw.stay'],
    ['lockAll', 'lock', 'Lock all drawings', 'draw.lockAll'],
    ['hideAll', 'hide', 'Hide all drawings', 'draw.hideAll'],
    ['deleteAll', 'delete', 'Delete drawings…', 'draw.deleteAll'],
  ] as const
  for (const [name, icon, label, shortcut] of UTILITIES) {
    const b = el('button', 'draw-tool draw-utility')
    b.dataset.utility = name
    b.dataset.help = `drawbar:${name}`
    b.append(iconSvg(icon))
    b.title = `${label} (${keysOf(shortcut)})`
    b.setAttribute('aria-label', label)
    b.addEventListener('click', () => {
      o.utility(name)
      refresh()
    })
    utilityButtons.set(name, b)
    scroller.append(b)
  }
  const fold = el('button', 'draw-tool draw-fold')
  fold.append(iconSvg('fold'))
  fold.title = 'Hide the drawing tools'
  fold.dataset.help = 'drawbar:fold'
  fold.addEventListener('click', () => setFolded(true))
  inner.append(fold)

  /** Dónde se vio el sitio de la barra la última vez. */
  let seen = ''
  const showMore = () => {
    const more = moreToSee(scroller.scrollTop, scroller.clientHeight, scroller.scrollHeight)
    scroller.classList.toggle('more-above', more.above)
    scroller.classList.toggle('more-below', more.below)
  }
  function refit() {
    const { top, bottom } = host.getBoundingClientRect()
    const now = [top, bottom, innerHeight].join()
    if (now === seen) return
    seen = now
    // Su botón se ha movido: la lista se quedaría flotando lejos de él (va con `fixed`).
    closeMenu()
    inner.style.maxHeight = `${barRoom(top, bottom, innerHeight)}px`
    showMore()
  }
  window.addEventListener('resize', refit)
  document.addEventListener('scroll', (e) => e.target === document && refit(), { passive: true })
  scroller.addEventListener(
    'scroll',
    () => {
      closeMenu()
      showMore()
    },
    { passive: true },
  )
  // Con el teclado, el botón con el foco sale del difuminado: para el navegador, debajo de él ya se
  // ve, y no movería nada. Con el ratón no: el botón se iría de debajo a medio clic.
  scroller.addEventListener('focusin', (e) => {
    const button = e.target as HTMLElement
    if (!button.matches(':focus-visible')) return
    const { top, bottom } = button.getBoundingClientRect()
    const from = scroller.scrollTop - scroller.getBoundingClientRect().top
    scroller.scrollTop = scrollToSee(
      top + from,
      bottom + from,
      scroller.scrollTop,
      scroller.clientHeight,
    )
  })
  // Sobre los botones la desplaza el navegador, sin pasarle nada a la página en los extremos
  // (`overscroll-behavior`, style.css). Sobre «, fuera de lo que se desplaza, aquí. Ctrl+rueda sigue
  // siendo el zoom del navegador.
  host.addEventListener(
    'wheel',
    (e) => {
      if (e.ctrlKey || scroller.contains(e.target as Node)) return
      if (scroller.scrollHeight <= scroller.clientHeight) return
      e.preventDefault()
      scroller.scrollBy({ top: wheelPixels(e.deltaY, e.deltaMode, scroller.clientHeight) })
    },
    { passive: false },
  )

  function setFolded(on: boolean) {
    foldedPref.set(on)
    host.classList.toggle('folded', on)
    o.folded()
  }

  function openMenu(group: BarGroup, box: HTMLElement) {
    if (menu?.dataset.group === group.id) return closeMenu()
    closeMenu()
    menu = el('div', 'draw-menu')
    menu.dataset.group = group.id
    menu.setAttribute('role', 'menu')
    menu.append(el('div', 'draw-menu-title', group.label))
    for (const kind of group.kinds) {
      const row = el('button', 'draw-menu-row')
      row.setAttribute('role', 'menuitem')
      row.dataset.kind = kind
      row.append(iconSvg(kind), el('span', 'draw-menu-name', labelOf(kind)))
      row.append(el('span', 'draw-menu-keys', keysOf(shortcutOf(kind))))
      row.addEventListener('click', () => {
        closeMenu()
        o.arm(kind)
        used(kind)
        refresh()
      })
      menu.append(row)
    }
    const r = box.getBoundingClientRect()
    menu.style.left = `${Math.round(r.right + 4)}px`
    document.body.append(menu)
    menu.style.top = `${popupTop(r.top, menu.offsetHeight, innerHeight)}px`
  }

  function used(kind: string) {
    const group = GROUPS.find((g) => g.kinds.includes(kind))
    if (!group) return
    lastUsed.set({ ...lastUsed.get(), [group.id]: kind })
    paintGroup(group)
  }

  function paintGroup(group: BarGroup) {
    const b = groupButtons.get(group.id)
    if (!b) return
    const kind = shownKind(group, lastUsed.get()[group.id])
    b.replaceChildren(iconSvg(kind))
    b.dataset.kind = kind
    b.title = `${labelOf(kind)} (${keysOf(shortcutOf(kind))})`
    b.setAttribute('aria-label', labelOf(kind))
  }

  function refresh() {
    const s = o.state()
    for (const group of GROUPS) {
      paintGroup(group)
      const b = groupButtons.get(group.id)
      const kind = b?.dataset.kind
      // La cruz está encendida cuando no hay nada armado.
      const on = !s.ruler && s.tool === (kind === 'cross' ? null : kind)
      b?.classList.toggle('on', on)
    }
    const set = (name: string, on: boolean, extra?: string) => {
      const b = utilityButtons.get(name)
      if (!b) return
      b.classList.toggle('on', on)
      b.setAttribute('aria-pressed', String(on))
      if (extra !== undefined) b.dataset.state = extra
    }
    set('ruler', s.ruler)
    set('magnet', s.magnet !== 'off', s.magnet)
    set('stay', s.stay)
    set('lockAll', s.locked)
    utilityButtons.get('lockAll')?.replaceChildren(iconSvg(s.locked ? 'lock' : 'unlock'))
    set('hideAll', s.hidden)
    utilityButtons.get('hideAll')?.replaceChildren(iconSvg(s.hidden ? 'hide' : 'show'))
  }

  host.classList.toggle('folded', foldedPref.get())
  refresh()
  return { refresh, used, refit }
}

/** Las fichas de la barra, de cada grupo y de cada utilidad (formato de docs/panel.md, "Las fichas
 *  de ayuda"). Las teclas, por su nombre ({key:…}), como las demás. */
const HELPS: Record<string, Help> = {
  drawbar: {
    title: 'Drawing tools',
    text: 'Dibujos sobre los gráficos de la sección, guardados solos con el espacio de trabajo.',
    blocks: [
      {
        title: 'Cómo',
        rows: [
          ['clic', 'arma la herramienta del grupo; el primer clic en un gráfico lo elige'],
          ['▾', 'todas las del grupo, con su Alt+ y su tecla del leader'],
          ['Esc', 'el punto a medias, la herramienta, la selección'],
        ],
      },
    ],
  },
  'drawbar:cursors': { title: 'Cross', text: 'La cruz de siempre: desarma la herramienta.' },
  'drawbar:lines': {
    title: 'Trend line tools',
    text: 'Tendencia, rayo, horizontal y su rayo, vertical (por todas las franjas) y canal.',
  },
  'drawbar:fib': {
    title: 'Gann and Fibonacci',
    text: 'Retroceso de Fibonacci (niveles 0 a 1) y su extensión con tres puntos.',
  },
  'drawbar:measure': {
    title: 'Forecasting and measurement',
    text: 'Posición larga y corta, previsión y el rango de fecha y precio, que se guarda.',
  },
  'drawbar:shapes': { title: 'Geometric shapes', text: 'Rectángulo y camino con flecha.' },
  'drawbar:notes': {
    title: 'Annotation',
    text: 'Texto, nota (se abre al pasar el ratón) y etiqueta de precio.',
  },
  'drawbar:ruler': {
    title: 'Ruler',
    text: 'Mide de un punto a otro: Δprecio, %, velas del marco y tiempo. No se guarda.',
    warn: 'Se va con el siguiente clic o con Esc.',
  },
  'drawbar:magnet': {
    title: 'Magnet',
    text: 'Pega cada punto a la apertura, el máximo, el mínimo o el cierre de la vela.',
    blocks: [{ title: 'Clic', text: 'débil → fuerte → apagado; se recuerda en el navegador.' }],
  },
  'drawbar:stay': {
    title: 'Stay in drawing mode',
    text: 'La herramienta sigue armada tras cada dibujo, como la mayúscula en Space d.',
  },
  'drawbar:lockAll': {
    title: 'Lock all drawings',
    text: 'Ninguno se mueve ni se borra; se siguen seleccionando y copiando.',
    blocks: [{ title: 'Dónde', text: 'del espacio de trabajo: cuenta para su "•".' }],
  },
  'drawbar:hideAll': {
    title: 'Hide all drawings',
    text: 'Ocultos, no borrados; el ⧉ los sigue dando.',
    blocks: [{ title: 'Dónde', text: 'del espacio de trabajo: cuenta para su "•".' }],
  },
  'drawbar:deleteAll': {
    title: 'Delete drawings…',
    text: 'Borra los del instrumento en el espacio, tras preguntar cuántos; los bloqueados, no.',
    warn: 'Ctrl+Z los devuelve todos.',
  },
  'drawbar:position': {
    title: 'Long / short position',
    text: 'Sus números, del panel: reglas de Hyperliquid de hoy, como el simulador.',
    blocks: [
      {
        title: 'Qué ves',
        rows: [
          ['R:R', 'neto (con costes de entrar y salir) y bruto'],
          ['Funding', 'media de 7 días del grabado; fuera del R:R'],
        ],
      },
    ],
    warn: 'Stop más allá de la liquidación: se pierde el margen.',
  },
  'drawbar:fold': {
    title: 'Hide the bar',
    text: 'Gana 32 px; una pestaña fina la vuelve a abrir.',
  },
  'drawbar:selected': {
    title: 'Selected drawing',
    text: 'Color, grosor, run, bloquear y borrar. Dibujando otra cosa, se oculta.',
    blocks: [
      {
        title: 'Teclas',
        rows: [
          [k('draw.settings'), 'sus ajustes, como el doble clic'],
          [k('draw.delete'), 'lo borra'],
          ['Ctrl+C, X, V, D', 'copiar, cortar, pegar, duplicar'],
          ['Flechas', 'una vela o un paso de precio; con Mayús, diez'],
        ],
      },
    ],
  },
}
for (const [key, help] of Object.entries(HELPS)) setHelp(key, help)
