// La ayuda integrada: al pasar el ratón por algo con `data-help`, un recuadro explica qué es y,
// si tiene entrada en el cayiglosario (src/cayiforge/panel/glossary.md), la añade debajo. El nombre va en
// inglés, como la interfaz; la explicación y el glosario, en español (lang="es"). `data-help` es
// una clave del registro ('metric:total_return', 'panel:price'); el texto de las métricas y el
// glosario vienen de /api/help.
//
// Una ficha (docs/panel.md, "Las fichas de ayuda"): una línea de qué es y, si aportan, bloques
// cortos con título (un párrafo, filas etiqueta → significado o las dos cosas), el "Ojo" y las
// relacionadas. Se construye con nodos, nunca con innerHTML: el texto de la ayuda no es HTML. Las
// que aún no se han reescrito son solo un párrafo (`text`) y se ven como antes.
//
// Dónde sale: siempre pegada a lo que la abre, y sin taparlo nunca.
// Lo que está dentro de una lista vertical (un elemento con `data-help-side`,
// como la ficha del run), al lado de la lista, a la altura de su fila, para no tapar las filas
// vecinas; lo demás (botones, pestañas), justo debajo o justo encima, aunque tape una fila de
// pestañas mientras se ve. Si no cabe ni en columnas, en una, con scroll: solo entonces se puede
// tocar (se queda abierta si el puntero va de su elemento a ella, y la rueda o AvPág y RePág la
// desplazan); si no, no recoge el ratón.
//
// Con "Help on hover" apagada (menú ⚙), no sale al pasar el ratón sino al pulsar, y solo en lo
// que no hace nada al pulsarlo (filas, valores, avisos): un botón o una pestaña hacen solo lo
// suyo, y con Alt+clic enseñan su ayuda en vez de actuar.

import { isField, keyText } from './keys'
import type { Toggle } from './options'
import { pref } from './prefs'

/** Un bloque de una ficha: su título y un párrafo, filas etiqueta → significado, o las dos. */
export interface HelpBlock {
  /** En español, corto ("Qué ves", "Dónde se ve"). */
  title: string
  text?: string | null
  /** La etiqueta, un símbolo o un nombre de la interfaz (en inglés); el significado, en español;
   *  y, si la fila define algo, su categoría ("fills", "hueco"), que va en negrita al principio
   *  del significado, con sus dos puntos. */
  rows?: readonly (readonly [label: string, text: string, category?: string])[]
}

export interface Help {
  title: string
  /** La línea de qué es. En una ficha aún sin reescribir, la explicación entera. */
  text: string
  /** Los bloques, en el orden de docs/panel.md y solo los que aporten. */
  blocks?: readonly HelpBlock[]
  /** El "Ojo": la trampa, o lo que no es. Lo único con énfasis. */
  warn?: string | null
  /** Las relacionadas, en una línea. */
  related?: string | null
  /** El nombre en el código (p. ej. la clave de metrics.json), para buscarlo en docs y datos. */
  code?: string
  /** Término del cayiglosario, tal cual va en negrita allí. */
  glossary?: string | null
}

const registry = new Map<string, Help>()
let glossary: Record<string, string> = {}
const tip = document.createElement('div')
tip.className = 'help-tip'
tip.hidden = true
/** Lo que se ve de la ficha; si no cabe, con scroll (setScrolling). */
const content = document.createElement('div')
content.className = 'help-content'
/** Con scroll, el degradado al pie mientras queda texto por debajo: que se note que hay más. */
const fade = document.createElement('div')
fade.className = 'help-fade'
fade.hidden = true
tip.append(content, fade)
document.body.append(tip)
content.addEventListener('scroll', showFade)

/** Registra la ayuda de los elementos con `data-help="${key}"`. */
export function setHelp(key: string, help: Help) {
  registry.set(key, help)
}

/** Guarda las entradas del cayiglosario (de /api/help), por su término. */
export function setGlossary(entries: Record<string, string>) {
  glossary = entries
}

/** Lo que dice el recuadro de `key`, como texto (para la prueba en el navegador). */
export function helpText(key: string): string | null {
  const help = registry.get(key)
  if (!help) return null
  const div = document.createElement('div')
  div.append(render(help))
  return div.textContent
}

/** Un recuadro suelto con la ficha `what` (su clave en el registro, o la ficha misma), sin colocar,
 *  en una columna y entera (sin scroll), como sale con sitio de sobra; null si no la hay. La base
 *  de helpColumns. */
function helpCard(what: string | Help): HTMLElement | null {
  const help = typeof what === 'string' ? registry.get(what) : what
  if (!help) return null
  const card = element('div', null, 'help-tip')
  const inside = element('div', null, 'help-content')
  inside.append(render(help))
  card.append(inside)
  return card
}

/** Las claves de las fichas ya reescritas con el esquema (con bloques, "Ojo" o relacionadas):
 *  las que mide la prueba del tope de líneas (smoke.mjs). */
export const schemaKeys = (): string[] =>
  [...registry].filter(([, h]) => h.blocks?.length || h.warn || h.related).map(([k]) => k)

/** `help` con las teclas de sus textos puestas (keys.ts, k): se pinta con las de ese momento. */
function withKeys(help: Help): Help {
  const keyed = (text: string | null | undefined) => (text ? keyText(text) : text)
  return {
    ...help,
    title: keyText(help.title),
    text: keyText(help.text),
    warn: keyed(help.warn),
    related: keyed(help.related),
    blocks: help.blocks?.map((b) => ({
      title: keyText(b.title),
      text: keyed(b.text),
      rows: b.rows?.map(([label, text, category]) =>
        category === undefined
          ? ([keyText(label), keyText(text)] as const)
          : ([keyText(label), keyText(text), category] as const),
      ),
    })),
  }
}

/** Lo que lleva el recuadro: el nombre, el del código si lo hay y la explicación. */
function render(original: Help): DocumentFragment {
  const help = withKeys(original)
  const out = document.createDocumentFragment()
  out.append(element('b', help.title))
  if (help.code) out.append(' ', element('code', help.code))
  out.append(helpBody(help))
  return out
}

/** La explicación de `help` y su entrada del cayiglosario, si la tiene, sin su título: para
 *  enseñarla dentro de algo que ya lo lleva (los ajustes de un indicador, tras su ?). Va con los
 *  colores del recuadro si su contenedor tiene la clase `help-body` (style.css). */
export function helpBody(original: Help): DocumentFragment {
  const help = withKeys(original)
  const out = document.createDocumentFragment()
  out.append(spanish('p', help.text))
  const grid = blocksGrid(help)
  if (grid) out.append(grid)
  if (help.related) out.append(spanish('p', `Relacionadas: ${help.related}`, 'help-related'))
  const note = glossaryNote(help)
  if (note) out.append(note)
  return out
}

/** El "Ojo" y los bloques de `help` en una rejilla de dos columnas, con las etiquetas alineadas;
 *  null si no tiene ninguno. El Ojo va el primero, con su título encima del texto (style.css). Un
 *  bloque con filas lleva su título encima de ellas; uno de solo un párrafo va en una fila, con su
 *  título a la izquierda (así no gasta una línea en su título). */
function blocksGrid(help: Help): HTMLElement | null {
  const grid = element('div', null, 'help-rows')
  // Fi-5 = a: el Ojo, la primera tarjeta, justo debajo de la línea de qué es;
  // así es lo primero que se lee, también cuando la ficha no cabe y hay que desplazarla.
  if (help.warn) appendRow(newBlock(grid), spanish('span', 'Ojo', 'help-warn'), help.warn)
  for (const block of help.blocks ?? []) {
    const part = newBlock(grid)
    if (block.rows?.length) {
      part.append(spanish('div', block.title, 'help-block-title'), ' ')
      if (block.text) part.append(spanish('p', block.text, 'help-wide'))
      for (const [label, text, category] of block.rows) {
        if (!category) appendRow(part, element('span', label), text)
        else appendRow(part, element('span', label, 'help-has-category'), text, category)
      }
    } else if (block.text) {
      appendRow(part, spanish('span', block.title, 'help-block-label'), block.text)
    }
  }
  return grid.childElementCount ? grid : null
}

/** Un bloque nuevo al final de `grid`. Es una subrejilla: así queda alineado con los demás y
 *  entero en una columna del recuadro. */
function newBlock(grid: HTMLElement): HTMLElement {
  return grid.appendChild(element('div', null, 'help-block'))
}

/** Una fila de `block`: `label` y, a su derecha, `text`, en español. Entre los dos, un espacio que
 *  la rejilla no pinta, para que el texto de la ficha (helpText) no los pegue ("Ojo con…"). */
function appendRow(block: HTMLElement, label: HTMLElement, text: string, category?: string) {
  const meaning = spanish('span', text)
  // La categoría, en negrita al principio del significado; en cada fila, una sola cosa en negrita.
  if (category) meaning.prepend(element('b', `${category}:`, 'help-category'), ' ')
  // De la segunda fila de un bloque en adelante, un filete encima (style.css).
  if (block.querySelector('.help-row-label')) {
    label.classList.add('help-rule')
    meaning.classList.add('help-rule')
  }
  label.classList.add('help-row-label')
  block.append(label, ' ', meaning)
}

/** La entrada del cayiglosario de `help`, con su término delante; null si no la tiene. */
function glossaryNote(help: Help): HTMLElement | null {
  const entry = help.glossary ? glossary[help.glossary] : undefined
  if (!entry) return null
  const note = element('div', null, 'glossary')
  note.lang = 'es'
  note.append(element('span', `Cayiglosario · ${help.glossary}`), inline(entry))
  return note
}

/** Un elemento `tag` con `text` (sin interpretar: nunca HTML) y la clase `className`. */
function element(tag: string, text: string | null, className?: string): HTMLElement {
  const e = document.createElement(tag)
  if (text !== null) e.textContent = text
  if (className) e.className = className
  return e
}

/** Un elemento en español con `text`, cuyo `código` va en <code>. */
function spanish(tag: string, text: string, className?: string): HTMLElement {
  const e = element(tag, null, className)
  e.lang = 'es'
  e.append(inline(text))
  return e
}

/** Texto de Markdown con solo `código` (lo único que dejan el glosario y las explicaciones). */
function inline(text: string): DocumentFragment {
  const out = document.createDocumentFragment()
  // Con el grupo, las partes impares son el código; una ` sin pareja se queda como texto.
  text.split(/`([^`]+)`/).forEach((part, i) => {
    if (part) out.append(i % 2 ? element('code', part) : document.createTextNode(part))
  })
  return out
}

/** `s` con lo que el HTML interpretaría (`&`, `<`, `>` y las comillas) escapado, para meterlo en
 *  un texto o un atributo. */
export function escapeHtml(s: string): string {
  return s.replace(/[&<>"']/g, (ch) => `&#${ch.charCodeAt(0)};`)
}

/** Si la ayuda sale sola al pasar el ratón; apagada, al pulsar (opción del menú ⚙). */
const helpOnHover = pref('helpOnHover', true)

/** La opción del menú ⚙ que la enciende y la apaga. */
export const HELP_ON_HOVER: Toggle = {
  label: 'Help on hover',
  value: helpOnHover,
  help: {
    title: 'Help on hover',
    text: 'Cuándo sale la ayuda, como esta.',
    blocks: [
      {
        title: 'Qué cambia',
        rows: [
          ['encendida', 'sale sola al pasar el ratón (cursor con ?); de fábrica'],
          [
            'apagada',
            'al pulsar una métrica, un valor o un aviso; se cierra al salir, con Esc o con ' +
              'otro clic',
          ],
          ['Alt+clic', 'en un botón o una pestaña, su ayuda en vez de actuar'],
        ],
      },
    ],
  },
  onChange: () => {
    hideHelp()
    markMode()
  },
}

/** Con la ayuda al pulsar, los controles no enseñan el cursor con ? (style.css). */
function markMode() {
  document.documentElement.classList.toggle('help-on-click', !helpOnHover.get())
}
markMode()

/** El elemento con ayuda (registrada) en `node` o por encima. */
function helpTarget(node: EventTarget | null): HTMLElement | null {
  const target = node instanceof Element ? node.closest<HTMLElement>('[data-help]') : null
  return target && registry.has(target.dataset.help!) ? target : null
}

/** Un control: ya hace algo al pulsarlo (dockview pone sus pestañas en `.dv-tab`). */
const isControl = (el: Element) => el.closest('button, input, select, label, .dv-tab') !== null

/** El elemento cuya ayuda se ve, o null. */
let current: HTMLElement | null = null

function show(target: HTMLElement) {
  stay()
  current = target
  content.replaceChildren(render(registry.get(target.dataset.help!)!))
  tip.hidden = false
  place(target)
  content.scrollTop = 0
  showFade()
}

/** Cierra el recuadro, si está abierto (p. ej. al abrir un menú debajo del elemento). */
export function hideHelp() {
  stay()
  current = null
  tip.hidden = true
}

/** Si la ficha abierta se puede tocar: solo cuando no cabe y lleva scroll (setScrolling). */
const touchable = () => !tip.hidden && tip.classList.contains('help-scrolls')

/** La gracia, en ms, con la que una ficha que se puede tocar sigue abierta cuando el puntero sale
 *  de su elemento y de ella: lo justo para cruzar el hueco de MARGIN px que los separa. */
const GRACE_MS = 200
let leaving: ReturnType<typeof setTimeout> | undefined
/** Dónde está el puntero y sobre qué, para cuando acaba la gracia. */
let pointer: { x: number; y: number; over: EventTarget | null } = { x: -1, y: -1, over: null }

/** El puntero ha vuelto al elemento o a su ficha: se queda abierta. */
function stay() {
  clearTimeout(leaving)
  leaving = undefined
}

/** El puntero ha salido del elemento y de su ficha, que se puede tocar, al pasillo entre ellos o a
 *  algo sin ayuda: se cierra pasados GRACE_MS, salvo que entre tanto vuelva a uno de los dos; si
 *  para entonces está en el pasillo, se espera otra vez. Al cerrarse, sale la ayuda de lo que haya
 *  debajo, como al pasar. */
function leave() {
  if (leaving !== undefined) return
  leaving = setTimeout(() => {
    leaving = undefined
    if (!current) return
    if (inCorridor(current, pointer.x, pointer.y)) return leave()
    hideHelp()
    const target = helpTarget(pointer.over)
    if (target && helpOnHover.get()) show(target)
  }, GRACE_MS)
}

/** Si (`x`, `y`) está en el pasillo invisible entre `target` y su ficha: el hueco que los separa,
 *  a lo largo de lo que tienen enfrente (debajo o encima: a todo el ancho de los dos; al lado, a
 *  la altura del elemento). Un elemento que ya no está en la página no tiene pasillo: medido, su
 *  recuadro es (0, 0, 0, 0), y el hueco iría de la esquina de la ventana a la ficha; con el puntero
 *  dentro, la gracia se renovaría sin fin y la ficha se quedaría abierta y huérfana. */
function inCorridor(target: HTMLElement, x: number, y: number): boolean {
  if (!target.isConnected) return false
  const a = target.getBoundingClientRect()
  const t = tip.getBoundingClientRect()
  const between = (v: number, p: number, q: number) => Math.min(p, q) <= v && v <= Math.max(p, q)
  if (t.top >= a.bottom || t.bottom <= a.top) {
    const [gapTop, gapBottom] = t.top >= a.bottom ? [a.bottom, t.top] : [t.bottom, a.top]
    return (
      between(y, gapTop, gapBottom) &&
      between(x, Math.min(a.left, t.left), Math.max(a.right, t.right))
    )
  }
  const [gapLeft, gapRight] = t.left >= a.right ? [a.right, t.left] : [t.right, a.left]
  return between(x, gapLeft, gapRight) && between(y, a.top, a.bottom)
}

document.addEventListener(
  'pointermove',
  (e) => (pointer = { x: e.clientX, y: e.clientY, over: e.target }),
  { passive: true },
)
document.addEventListener('pointerover', (e) => {
  pointer = { x: e.clientX, y: e.clientY, over: e.target }
  if (tip.contains(e.target as Node)) return stay()
  const target = helpTarget(e.target)
  if (target === current) return stay()
  // Con la ficha tocable, camino de ella: por el pasillo o por algo sin ayuda, con gracia; sobre
  // otro elemento con ayuda fuera del pasillo, ya se ha ido a él.
  if (current && touchable() && (!target || inCorridor(current, e.clientX, e.clientY)))
    return leave()
  hideHelp()
  if (target && helpOnHover.get()) show(target)
})
// En captura, para que un Alt+clic en un control enseñe su ayuda sin que el control actúe. Las
// pestañas de dockview se activan ya al apretar (pointerdown), antes del click: no lo hacen si
// llega con defaultPrevented, y sin propagarse tampoco activa su grupo.
document.addEventListener(
  'pointerdown',
  (e) => {
    const target = helpTarget(e.target)
    if (e.altKey && target && isControl(target)) {
      e.preventDefault()
      e.stopPropagation()
    }
  },
  true,
)
document.addEventListener(
  'click',
  (e) => {
    // Dentro de la ficha (con scroll, en su barra), ni la cierra ni abre otra.
    if (tip.contains(e.target as Node)) return
    const target = helpTarget(e.target)
    if (e.altKey && target && isControl(target)) {
      e.preventDefault()
      e.stopPropagation()
      if (target !== current) show(target)
      return
    }
    if (helpOnHover.get()) return
    // Con la ayuda al pulsar, un clic cierra la que haya y abre la de lo pulsado, salvo que fuera
    // esa misma (así un segundo clic la cierra).
    const wasShown = target === current
    hideHelp()
    if (target && !wasShown && !isControl(target)) show(target)
  },
  true,
)
document.addEventListener('keydown', (e) => e.key === 'Escape' && hideHelp())
// Con scroll, AvPág y RePág la desplazan una página (menos una línea, para no perder el hilo),
// salvo que el foco esté en algo que las use (pageKeysAreTaken). Ni el panel (keys.ts) ni Vimium
// las usan. En captura, antes que nadie.
addEventListener(
  'keydown',
  (e) => {
    const page = { PageDown: 1, PageUp: -1 }[e.key]
    if (!page || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey || !current || !touchable())
      return
    if (pageKeysAreTaken(document.activeElement)) return
    e.preventDefault()
    e.stopPropagation()
    const line = parseFloat(getComputedStyle(content).lineHeight)
    content.scrollBy({ top: page * Math.max(line, content.clientHeight - line) })
  },
  true,
)

/** Si AvPág y RePág son de lo que tiene el foco (`focus`) y no de la ficha abierta, que las
 *  quiere salvo que el foco esté en algo que las use: un campo (isField, de keys.ts) o algo con
 *  scroll que no contenga la ficha (él o lo que lo contiene, salvo la página), como la tabla de
 *  Trades (vtable.ts) con filas por ver. Con el foco en ninguno, en la ficha, en un botón de la
 *  barra o en un grupo de dockview (donde queda tras un clic en un gráfico), son de la ficha. */
function pageKeysAreTaken(focus: Element | null): boolean {
  if (!focus || tip.contains(focus)) return false
  if (isField(focus)) return true
  for (let e: Element | null = focus; e && !e.contains(tip); e = e.parentElement)
    if (scrolls(e)) return true
  return false
}

/** Si `e` tiene scroll vertical y algo por ver con él: un `overflow: auto` que no desborda (los
 *  contenedores de dockview) no cuenta. */
function scrolls(e: Element): boolean {
  return /auto|scroll/.test(getComputedStyle(e).overflowY) && e.scrollHeight > e.clientHeight + 1
}

// Al salir de la ventana no llega otro pointerover; al desplazar, el recuadro quedaría fuera (salvo
// si lo que se desplaza es la propia ficha).
document.addEventListener('pointerout', (e) => e.relatedTarget || hideHelp())
document.addEventListener('scroll', (e) => e.target === content || hideHelp(), true)

/** El hueco entre el recuadro y su elemento, y entre el recuadro y el borde de la ventana. */
const MARGIN = 6
/** El ancho del texto de una columna del recuadro (el `max-width` de .help-tip en style.css) y el
 *  hueco entre dos (el `column-gap` de .help-content). */
const COLUMN = 360
const COLUMN_GAP = 16
/** Lo que el recuadro suma a su texto, a lo ancho y a lo alto: su `padding` (10 px) y su borde
 *  (1 px), a los dos lados (style.css; sin `box-sizing`, el ancho y el alto son los del texto). */
const CHROME_X = 22
const CHROME_Y = 22

/** Dónde va el recuadro de `target`: pegado a él y sin taparlo (Fi-6b). En una lista
 *  (`data-help-side`), al lado de la lista y a la altura del elemento (besideLists); con listas
 *  dentro de listas (la ficha del run, y en ella cada sección), al lado de la de más fuera que deje
 *  sitio: con la ficha a lo ancho, al lado de la columna de la fila. Lo demás, o si al lado de
 *  ninguna lista cabe ni con scroll, justo debajo o justo encima (stuckTo); de una pestaña, de su
 *  fila, que es donde va el cursor después. Puede tapar lo que haya, también otra fila de pestañas
 *  o la barra, salvo su elemento. */
function place(target: HTMLElement) {
  const anchor = target.getBoundingClientRect()
  // En orden del documento: de la de más fuera a la de más dentro.
  const lists = [...document.querySelectorAll('[data-help-side]')]
    .filter((l) => l.contains(target))
    .map((l) => l.getBoundingClientRect())
  const row = target.closest('.dv-tabs-and-actions-container')?.getBoundingClientRect() ?? anchor
  const spot = besideLists(lists, anchor) ?? stuckTo(row, anchor.left)
  if (!spot) {
    current = null
    tip.hidden = true
    return
  }
  tip.style.left = `${spot.left}px`
  tip.style.top = `${spot.top}px`
}

/** Dónde va el recuadro junto a una de `lists` (besideList), a la altura de `anchor` (más arriba
 *  si no cabe hasta abajo): en una columna o, si de alto no cabe en la ventana, en más (más ancho
 *  y más bajo), mientras quepan a un lado de la lista; y si ni así, en una, a toda la altura de la
 *  ventana, con scroll. `undefined` si ni en una columna cabe al lado de ninguna. */
function besideLists(lists: DOMRect[], anchor: DOMRect): { left: number; top: number } | undefined {
  const tall = innerHeight - 2 * MARGIN
  const beside = (width: number) =>
    lists.map((l) => besideList(l, width)).find((x) => x !== undefined)
  for (let columns = 1; columns <= mostColumns(); columns++) {
    const { width, height } = setColumns(columns)
    const left = beside(width)
    if (left === undefined) break
    if (height <= tall)
      return { left, top: Math.max(MARGIN, Math.min(anchor.top, innerHeight - MARGIN - height)) }
  }
  const size = setScrolling(tall)
  const left = size ? beside(size.width) : undefined
  return left === undefined ? undefined : { left, top: MARGIN }
}

/** El `left` del recuadro de ancho `width` junto a la lista: a su izquierda o, si no cabe, a su
 *  derecha; `undefined` si no cabe a ningún lado. */
function besideList(list: DOMRect, width: number): number | undefined {
  if (list.left - MARGIN - width >= MARGIN) return list.left - MARGIN - width
  if (list.right + MARGIN + width <= innerWidth - MARGIN) return list.right + MARGIN
  return undefined
}

/** Dónde va el recuadro de algo que no está en una lista: justo debajo de `anchor` (el elemento o
 *  su fila de pestañas) o, si ahí no cabe, justo encima, en una columna que empieza en `from` (el
 *  borde izquierdo del elemento) si cabe. Si a ningún lado cabe, en más columnas (más ancho y más
 *  bajo, sin alargar las líneas) hasta que quepa; y si ni a todo el ancho, en una columna, con
 *  scroll, del lado con más sitio (a igual sitio, debajo): "Cuando de ninguna manera cabe,
 *  permitimos scroll dentro del desplegable de la ayuda". `undefined` si ni así
 *  se ve una línea (setScrolling): entonces no sale. */
function stuckTo(anchor: DOMRect, from: number): { left: number; top: number } | undefined {
  const leftOf = (width: number) => Math.min(Math.max(MARGIN, from), innerWidth - width - MARGIN)
  const below = innerHeight - MARGIN - (anchor.bottom + MARGIN)
  const above = anchor.top - MARGIN - MARGIN
  for (let columns = 1; columns <= mostColumns(); columns++) {
    const { width, height } = setColumns(columns)
    if (height <= below) return { left: leftOf(width), top: anchor.bottom + MARGIN }
    if (height <= above) return { left: leftOf(width), top: anchor.top - MARGIN - height }
  }
  const size = setScrolling(Math.max(below, above))
  if (!size) return undefined
  const top = below >= above ? anchor.bottom + MARGIN : anchor.top - MARGIN - size.height
  return { left: leftOf(size.width), top }
}

/** Cuántas columnas caben en un recuadro a todo el ancho de la ventana (al menos una). */
const mostColumns = () =>
  Math.max(1, Math.floor((innerWidth - 2 * MARGIN - CHROME_X + COLUMN_GAP) / (COLUMN + COLUMN_GAP)))

/** Pone el texto del recuadro en `columns` columnas, entero y sin scroll, y devuelve su tamaño. Lo
 *  mide en la esquina de arriba a la izquierda: con el ancho automático, un `position: fixed`
 *  encoge al hueco que le queda a la derecha de su `left`, así que donde quedó el anterior
 *  cambiaría el ancho y el alto (y con ellos, las columnas y el lado). */
function setColumns(columns: number): DOMRect {
  tip.style.left = '0px'
  tip.style.top = '0px'
  content.style.maxHeight = ''
  tip.classList.remove('help-scrolls')
  tip.style.removeProperty('--help-bar')
  layOut(tip, content, columns)
  return tip.getBoundingClientRect()
}

/** Pone la ficha en una columna, con scroll, para que el recuadro entero mida `maxHeight`, y
 *  devuelve su tamaño; null si así no se ve ni una línea (en una ventana muy baja: abierto, el
 *  recuadro, con su borde y su relleno, se saldría de su sitio). La barra de scroll se lleva su
 *  ancho del recuadro, no del texto: las líneas se parten igual que sin ella. */
function setScrolling(maxHeight: number): DOMRect | null {
  setColumns(1)
  const text = maxHeight - CHROME_Y
  if (text < parseFloat(getComputedStyle(content).lineHeight)) return null
  tip.classList.add('help-scrolls')
  content.style.maxHeight = `${text}px`
  const bar = content.offsetWidth - content.clientWidth
  tip.style.maxWidth = 'none'
  tip.style.setProperty('--help-bar', `${bar}px`)
  content.style.width = `${COLUMN + bar}px`
  return tip.getBoundingClientRect()
}

/** Con scroll, el degradado al pie solo mientras queda texto por debajo. */
function showFade() {
  fade.hidden = !(
    tip.classList.contains('help-scrolls') &&
    content.scrollTop + content.clientHeight < content.scrollHeight - 1
  )
}

/** Pone el texto `inside` de la ficha `card` en `columns` columnas de COLUMN px, entero, con las
 *  columnas igualadas (fillColumns). */
function layOut(card: HTMLElement, inside: HTMLElement, columns: number) {
  inside.style.columnCount = columns > 1 ? String(columns) : ''
  card.style.maxWidth = columns > 1 ? 'none' : ''
  inside.style.width = columns > 1 ? `${columns * COLUMN + (columns - 1) * COLUMN_GAP}px` : ''
  unfill(inside)
  if (columns > 1) fillColumns(inside, columns)
}

/** Una ficha suelta, `what` (su clave en el registro, o una ficha sin registrar, como las de prueba),
 *  en `columns` columnas, entera y con las columnas igualadas, fuera de la vista (a la izquierda de
 *  la ventana); null si no la hay. Para la prueba en el navegador (smoke.mjs): en una columna,
 *  cuenta sus líneas y mira su formato; en más, cómo se estiran las tarjetas. Quien la pide la
 *  quita. */
export function helpColumns(what: string | Help, columns: number): HTMLElement | null {
  const card = helpCard(what)
  if (!card) return null
  Object.assign(card.style, { left: '-4000px', top: '0px' })
  document.body.append(card)
  layOut(card, card.firstElementChild as HTMLElement, columns)
  return card
}

/** Las piezas del texto `inside` en el orden en que se reparten por las columnas: lo de fuera de
 *  la rejilla (título, párrafos, glosario) y cada bloque de la rejilla. */
const pieces = (inside: HTMLElement): HTMLElement[] =>
  [...inside.children].flatMap((e) =>
    e.classList.contains('help-rows') ? [...e.children] : [e],
  ) as HTMLElement[]

/** Una tarjeta: una pieza con fondo propio (style.css). */
const isCard = (e: HTMLElement) => getComputedStyle(e).backgroundColor !== 'rgba(0, 0, 0, 0)'

/** Deshace fillColumns en `inside`. */
function unfill(inside: HTMLElement) {
  inside.style.height = ''
  inside.style.columnFill = ''
  for (const p of pieces(inside)) {
    p.style.height = ''
    p.classList.remove('help-filled')
    delete p.dataset.fill
  }
}

/** Las piezas que se ven del texto `inside`, repartido en `columns` columnas, agrupadas por la
 *  columna en la que han caído, de izquierda a derecha y cada una de arriba abajo. */
function piecesByColumn(inside: HTMLElement, columns: number): HTMLElement[][] {
  const box = inside.getBoundingClientRect()
  const pitch = (box.width + COLUMN_GAP) / columns
  const byColumn: HTMLElement[][] = Array.from({ length: columns }, () => [])
  for (const p of pieces(inside)) {
    const r = p.getBoundingClientRect()
    if (!r.height) continue
    byColumn[Math.min(columns - 1, Math.max(0, Math.floor((r.left - box.left) / pitch)))].push(p)
  }
  return byColumn
}

/** Lo que tiene que llenar el texto de una tarjeta, como fracción del alto que tendría estirada,
 *  para estirarla (fillColumns). Cayi, 2026-11-25: "cuando las tarjetas cubran poco espacio, por
 *  ejemplo, menos de la mitad o un pelín más de la mitad. Entonces la tarjeta no se estire". Con
 *  0,6, "un pelín más de la mitad" (55-59 %) aún no se estira. */
const STRETCH_MIN_FILL = 0.6

/** Con `columns` columnas, el texto `inside` entero, todas acaban a la misma altura, la de la más
 *  larga ("estirar"; Cayi, 2026-11-25: "que no queden huecos no harmónicos abajo"). Fija el alto
 *  del texto y llena las columnas en orden (`column-fill: auto`), para que estirar una tarjeta no
 *  la pase a la columna siguiente; y alarga hasta abajo la última tarjeta de cada columna más
 *  corta, con su texto arriba, si así su texto llena al menos STRETCH_MIN_FILL de ella. Si no, o
 *  si la columna acaba en texto sin tarjeta, el blanco de debajo se queda. Cada tarjeta que mira
 *  lleva en `data-fill` lo que llenaría (para la prueba). */
function fillColumns(inside: HTMLElement, columns: number) {
  const box = inside.getBoundingClientRect()
  const used = piecesByColumn(inside, columns).filter((ps) => ps.length)
  if (used.length < 2) return
  const bottomOf = (ps: HTMLElement[]) =>
    Math.max(...ps.map((p) => p.getBoundingClientRect().bottom))
  const bottom = Math.max(...used.map(bottomOf))
  inside.style.height = `${box.height}px`
  inside.style.columnFill = 'auto'
  for (const ps of used) {
    const extra = bottom - bottomOf(ps)
    if (extra < 1) continue
    const last = ps[ps.length - 1]
    if (!isCard(last)) continue
    const height = last.getBoundingClientRect().height
    const fill = height / (height + extra)
    last.dataset.fill = fill.toFixed(3)
    if (fill < STRETCH_MIN_FILL) continue
    last.style.height = `${height + extra}px`
    last.classList.add('help-filled')
  }
}
