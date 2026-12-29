// La página Data: qué hay en el catálogo, de solo lectura. Cada
// instrumento con sus marcos y el rango de cada uno, el de su funding, y cuánto hace de la última
// vela de 1m de Hyperliquid, sin umbral ni color de aviso: juzgar si es vieja es de `incubate`. Lo
// lee el servidor de los nombres de los archivos, sin coger el lock del catálogo
// (panel/catalogview.py): durante una escritura, una serie puede fallar o estar a medias, y
// entonces lo dice debajo de su instrumento (el resto se ve) y ↻ lo vuelve a pedir. Horas en UTC,
// como el resto del panel. Su ⧉ (y Alt+Shift+C) lo copia en texto (Hd-24, copytext.ts).

import { type CatalogData, getCatalog } from './api'
import { copiedNotice, dataText } from './copytext'
import { ago, utcText } from './format'
import { helpColumns, setHelp } from './help'
import { k, keyText, NO_SELECTION, shortcutFor } from './keys'
import { siteHeader } from './site'

const root = document.querySelector<HTMLElement>('#app')!
const top = document.createElement('div')
top.className = 'top'
top.append(siteHeader('data').element)
const page = document.createElement('main')
page.className = 'data-page'
root.replaceChildren(top, page)

/** Un elemento con su clase y su texto. */
function el<K extends keyof HTMLElementTagNameMap>(tag: K, className = '', text = '') {
  const e = document.createElement(tag)
  if (className) e.className = className
  e.textContent = text
  return e
}

/** La tabla de un instrumento: un marco por fila y el funding al final; debajo, lo que no se pudo
 *  leer bien, serie a serie. */
function instrumentTable(item: CatalogData['instruments'][number]): HTMLElement {
  const section = el('section', 'data-instrument')
  section.append(el('h3', '', item.id))
  const table = el('table')
  const head = el('tr')
  for (const title of ['', 'From', 'To']) head.append(el('th', '', title))
  table.append(head)
  const row = (label: string, first: string, last: string) => {
    const tr = el('tr')
    tr.append(el('th', '', label), el('td', '', utcText(first)), el('td', '', utcText(last)))
    table.append(tr)
  }
  for (const tf of item.timeframes) row(tf.tf, tf.first, tf.last)
  if (item.funding) row('funding', item.funding.first, item.funding.last)
  else if (!item.problems.some((p) => p.series === 'funding')) {
    const tr = el('tr', 'muted')
    tr.append(el('th', '', 'funding'), el('td', '', 'none'))
    table.append(tr)
  }
  section.append(table)
  for (const p of item.problems) section.append(el('p', 'data-error', `${p.series}: ${p.text}`))
  return section
}

/** Lo último que se leyó del catálogo, lo que copia ⧉; null mientras se lee o si falló. */
let shown: CatalogData | null = null
/** El aviso de ⧉ ("Copied N rows" o por qué no), que se va solo, como el de la barra del Lab. */
const notice = el('span', 'data-notice')
let noticeTimer = 0
function notify(text: string) {
  notice.textContent = text
  clearTimeout(noticeTimer)
  noticeTimer = window.setTimeout(() => (notice.textContent = ''), 2500)
}

/** Lo que copia ⧉: el catálogo como se ve (copytext.ts, dataText), o por qué no. */
const copyText = () =>
  shown ? dataText(shown) : { error: 'Nothing to copy yet: the catalog is loading' }

/** Copia la página en texto y lo dice al lado de ⧉. */
function copyPage() {
  const copied = copyText()
  if ('error' in copied) return notify(copied.error)
  navigator.clipboard.writeText(copied.text).then(
    () => notify(copiedNotice(copied)),
    (error: unknown) => notify(`Copy failed: ${error instanceof Error ? error.message : error}`),
  )
}

setHelp('data:copy', {
  title: `Copy as text (${k('view.copyPanel')})`,
  text:
    'Copia la página en texto, para pegarla en una hoja de cálculo o dársela a un agente: cuándo ' +
    'se leyó, la última vela de 1m de Hyperliquid y cada serie del catálogo, por tabuladores.',
})

/** Pide lo que hay en el catálogo y lo pinta; ↻ lo vuelve a pedir. */
async function show() {
  const reload = el('button', 'data-reload', '↻')
  reload.setAttribute('aria-label', 'Read the catalog again')
  reload.addEventListener('click', () => void show())
  const copy = el('button', 'icon copy')
  copy.type = 'button'
  copy.dataset.help = 'data:copy'
  copy.setAttribute('aria-label', `Copy as text (${keyText(k('view.copyPanel'))})`)
  copy.addEventListener('pointerdown', (e) => e.preventDefault())
  copy.addEventListener('click', copyPage)
  const head = el('div', 'data-head')
  head.append(el('h2', '', 'Data'), reload, copy, notice)
  shown = null
  page.replaceChildren(head, el('p', 'muted', 'Reading the catalog…'))
  let data: CatalogData
  try {
    data = await getCatalog()
  } catch (error) {
    page.replaceChildren(head, el('p', 'data-error', String(error)))
    return
  }
  shown = data
  head.insertBefore(el('span', 'muted', `read at ${utcText(data.read_at)}`), notice)
  const out: HTMLElement[] = [head]
  if (data.error) out.push(el('p', 'data-error', data.error))
  const last = data.hyperliquid_1m_last
  out.push(
    el(
      'p',
      'data-recorder',
      last
        ? `Hyperliquid 1m in this PC's catalog: last candle closed ${utcText(last)}, ` +
            ago(last, data.read_at)
        : "Hyperliquid 1m in this PC's catalog: no candles",
    ),
  )
  const grid = el('div', 'data-instruments')
  grid.append(...data.instruments.map(instrumentTable))
  out.push(grid)
  page.replaceChildren(...out)
}

void show()
// Alt+Shift+C, como en el Lab: aquí solo hay un panel, la página. Sin los demás atajos (no hay
// gráficos), con la misma regla de keys.ts para saber si la pulsación es suya.
window.addEventListener(
  'keydown',
  (e) => {
    const target = e.target instanceof HTMLElement ? e.target : null
    const inField = !!target && ['INPUT', 'SELECT', 'TEXTAREA'].includes(target.tagName)
    const focus = inField ? 'text' : 'none'
    const where = { inField, ownKeys: false, focus, overChart: false, ...NO_SELECTION } as const
    const found = shortcutFor(e, where)
    if (found?.name !== 'view.copyPanel') return
    e.preventDefault()
    if (!e.repeat) copyPage()
  },
  true,
)
// Para la prueba sin cabeza (web/smoke.mjs), como en el Lab: lo que copiaría ⧉, sin el
// portapapeles, y su ficha suelta, para medir sus líneas (helpColumns).
Object.assign(window, { cayiPanel: { copyText, helpColumns } })
