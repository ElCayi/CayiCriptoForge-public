// El panel de trades ("Trades"): las operaciones del run en una tabla virtual (vtable.ts). En un run
// de rejilla, dos vistas: Round trips (los ciclos, cuyo total es el Grid profit) y Unpaired lots
// (los lotes sin pareja: el Inventory PnL y la pérdida por liquidación); en los demás, Position
// history (trades.parquet). Qué enseña cada vista, sus totales y sus avisos, en tradesmodel.ts.
//
// Pide los datos solo cuando se ve por primera vez con cada run (/grid en un grid, /tables/trades
// en los demás), para no repartir el grid dos veces con la ficha. Pulsar una fila (o ↑ ↓ con el
// foco en la tabla) lleva el gráfico a las velas de sus fills, tal como las manda /chart, y las
// rodea con un anillo (main.ts).

import { type Columns, getGrid, getTable, type RunDetail } from './api'
import type { TradesViewState } from './copytext'
import { formatNumber, NO_QUOTE } from './format'
import { escapeHtml, setHelp } from './help'
import { formatMetricOf } from './runinfo'
import type { FillRef } from './shown'
import {
  columnsOf,
  DEFAULT_SORT,
  exitKinds,
  type Filters,
  fillRefsOf,
  filteredLine,
  firstViewOf,
  isFiltered,
  isGridRun,
  keepRow,
  NO_FILTERS,
  noticesOf,
  rowCount,
  type TotalLine,
  type TradesSource,
  tableOf,
  totalsOf,
  totalToneOf,
  VIEW_LABELS,
  type ViewId,
  viewsOf,
} from './tradesmodel'
import { createVirtualTable, filteredIndices, sortedOrder } from './vtable'

/** Lo que dice la línea de la fila elegida cuando sus dos fills caen en la misma vela. */
export const SAME_CANDLE = 'both fills in this candle'

/** Lo que pasó al saltar a las velas de una fila: la vela de su entrada y la de su salida en el
 *  gráfico al que saltó (null: /chart no trae ese fill en su marco), y su marco. */
export interface Jumped {
  entry: number | null
  exit: number | null
  tf: string
}

export interface TradesView {
  element: HTMLElement
  /** El run que se ve: olvida lo de antes y, si el panel se ve, pide lo suyo. */
  setRun(id: string, detail: RunDetail): void
  /** Vuelve a escribir la línea de la fila elegida con los datos de ahora del gráfico del salto
   *  (tras cargar otro marco, por ejemplo). */
  relocate(): void
  /** Vuelve a la vista con que se abre el run (`firstViewOf`; en un grid liquidado, Unpaired
   *  lots), aunque se hubiera elegido otra: el enlace de la línea de la liquidación de la ficha. */
  showFirstView(): void
  /** Lo que tiene la tabla, para la prueba sin cabeza. */
  state(): { view: ViewId | null; rows: number; rendered: number; selected: number | null }
  /** Lo que se ve, para copiarlo en texto (copytext.ts, tradesText): la vista, el filtro, el orden
   *  y las filas en su orden; null si aún no hay datos (no se ha visto con este run, o cargan). */
  snapshot(): TradesViewState | null
}

interface Options {
  /** Lleva el gráfico a las velas de los fills de una fila y las rodea (sin fills, quita los
   *  anillos). */
  jump(entry: FillRef | null, exit: FillRef | null): void
  /** Dónde caen hoy esos fills en el gráfico del salto, sin moverlo; null si no hay gráfico con
   *  datos. */
  locate(entry: FillRef | null, exit: FillRef | null): Jumped | null
}

/** Crea el panel, vacío hasta que se ve con un run. */
export function createTradesView({ jump, locate }: Options): TradesView {
  const element = document.createElement('div')
  element.className = 'host trades'
  const head = document.createElement('div')
  head.className = 'trades-head'
  const notices = document.createElement('div')
  notices.className = 'trades-notices'
  const picked = document.createElement('div')
  picked.className = 'trades-pick'
  picked.dataset.help = 'trades:pick'
  const table = createVirtualTable({ onPick: (i) => pick(i), onSort: (key) => sortBy(key) })
  element.append(head, notices, picked, table.element)

  let run: { id: string; detail: RunDetail } | null = null
  let source: TradesSource | null = null
  /** El run cuyos datos se están pidiendo o ya llegaron: para no pedirlos dos veces. */
  let asked: string | null = null
  let view: ViewId | null = null
  /** La vista que eligió la persona en este run: se respeta mientras siga en él (Fo-2-a). */
  let chosen: ViewId | null = null
  let filters: Filters = NO_FILTERS
  let sort = DEFAULT_SORT
  let order: number[] = []
  let selected: number | null = null

  const load = async () => {
    if (!run || asked === run.id) return
    const { id, detail } = run
    asked = id
    head.innerHTML = '<span class="muted">loading…</span>'
    let next: TradesSource
    try {
      // Un run de rejilla trae en su ficha el Breakdown check (grid_pnl.shown).
      if (isGridRun(detail.metrics)) {
        const grid = await getGrid(id)
        if (!grid) throw new Error(`${id}: no grid breakdown`)
        next = { kind: 'grid', grid }
      } else {
        const trades = 'trades' in detail.tables ? await getTable(id, 'trades') : {}
        next = {
          kind: 'positions',
          table: trades,
          openPositions: detail.open_positions ?? null,
          metrics: detail.metrics,
        }
      }
    } catch (error) {
      if (run?.id !== id) return
      asked = null
      head.innerHTML = `<p class="trades-error">${escapeHtml(String(error))}</p>`
      return
    }
    if (run?.id !== id) return
    source = next
    showView(chosen && viewsOf(next).includes(chosen) ? chosen : firstViewOf(next))
  }

  /** Enseña la vista `id` de fábrica: sin filtros, por cierre y sin fila elegida. */
  const showView = (id: ViewId) => {
    view = id
    filters = NO_FILTERS
    sort = DEFAULT_SORT
    unpick()
    draw()
  }

  const draw = () => {
    if (!source || !view) return
    const rows = tableOf(source, view)
    const count = rowCount(rows)
    const kept = rows ? filteredIndices(count, keepRow(rows, filters)) : []
    const columns = rows ? columnsOf(view, rows) : []
    const by = columns.find((c) => c.key === sort.key)?.sort
    order = by ? sortedOrder(kept, by, sort.dir) : kept
    head.innerHTML =
      viewTabs(source, view) +
      filterControls(rows, filters) +
      totals(source, view, rows, order, count, isFiltered(filters))
    notices.innerHTML = noticesOf(source, view)
      .map((n) => `<p class="warning" data-help="${n.help}">${escapeHtml(n.text)}</p>`)
      .join('')
    table.set(columns, order, sort.key, sort.dir)
    table.select(selected)
  }

  const sortBy = (key: string) => {
    sort = { key, dir: sort.key === key ? (-sort.dir as 1 | -1) : -1 }
    draw()
  }

  const unpick = () => {
    selected = null
    picked.textContent = ''
    jump(null, null)
  }

  const pick = (i: number) => {
    if (!source || !view) return
    const refs = fillRefsOf(source, view, i)
    selected = i
    table.select(i)
    table.reveal(i)
    jump(refs?.entry ?? null, refs?.exit ?? null)
    relocate()
  }

  /** La línea de la fila elegida, con dónde caen sus fills en el gráfico del salto ahora. */
  const relocate = () => {
    if (selected === null || !source || !view) return
    const refs = fillRefsOf(source, view, selected)
    const landed = refs ? locate(refs.entry, refs.exit) : null
    picked.textContent = pickLine(selected, refs?.exit ?? null, landed)
  }

  head.addEventListener('click', (e) => {
    const tab = e.target instanceof Element ? e.target.closest<HTMLElement>('[data-view]') : null
    if (!tab || !source || tab.dataset.view === view) return
    chosen = tab.dataset.view as ViewId
    showView(chosen)
  })
  // En captura: llega también un `change` que no burbujea (el de un script, como la prueba).
  head.addEventListener(
    'change',
    (e) => {
      const select = e.target instanceof HTMLSelectElement ? e.target : null
      if (!select) return
      // Con el foco en el desplegable, las flechas cambiarían el filtro en vez de mover el gráfico.
      select.blur()
      filters = { ...filters, [select.name]: select.value }
      unpick()
      draw()
    },
    true,
  )

  // La primera vez que se ve con cada run: detrás de otra pestaña no tiene tamaño, y pedir el
  // reparto en cada carga sería hacerlo para nadie (MC run 27).
  new ResizeObserver(() => {
    if (element.offsetWidth > 0) void load()
  }).observe(element)

  return {
    element,
    setRun: (id, detail) => {
      if (id !== run?.id) chosen = null
      run = { id, detail }
      source = null
      asked = null
      view = null
      order = []
      selected = null
      picked.textContent = ''
      notices.innerHTML = ''
      head.innerHTML = ''
      table.set([], [], DEFAULT_SORT.key, DEFAULT_SORT.dir)
      if (element.offsetWidth > 0) void load()
    },
    relocate,
    showFirstView: () => {
      // Sin datos todavía, `load` ya abre en esa vista.
      chosen = null
      if (source) showView(firstViewOf(source))
    },
    state: () => ({ view, rows: order.length, rendered: table.rendered(), selected }),
    snapshot: () =>
      run && source && view
        ? {
            runId: run.id,
            quote: run.detail.quote_currency ?? NO_QUOTE,
            source,
            view,
            filters,
            sort,
            order: [...order],
          }
        : null,
  }
}

/** Las pestañas de las vistas, con cuántas filas tiene cada una. */
function viewTabs(source: TradesSource, view: ViewId): string {
  return `<span class="trades-views">${viewsOf(source)
    .map((id) => {
      const n = rowCount(tableOf(source, id))
      return `<button type="button" data-view="${id}" data-help="trades:view:${id}"${
        id === view ? ' class="on"' : ''
      } aria-pressed="${id === view}">${VIEW_LABELS[id]} <span class="count">${n.toLocaleString('en-US')}</span></button>`
    })
    .join('')}</span>`
}

/** Los filtros: Side siempre y Exit kind si la tabla lo tiene (los lotes). */
function filterControls(rows: Columns | null, filters: Filters): string {
  if (!rows) return ''
  const select = (name: string, label: string, options: string[], value: string) =>
    `<label data-help="trades:${name}">${label} <select name="${name}">${['all', ...options]
      .map((o) => {
        const text = escapeHtml(o)
        return `<option value="${text}"${o === value ? ' selected' : ''}>${text}</option>`
      })
      .join('')}</select></label>`
  const exit = rows.exit ? select('exit', 'Exit kind', exitKinds(rows), filters.exit) : ''
  return `<span class="trades-filters">${select('side', 'Side', ['long', 'short'], filters.side)}${exit}</span>`
}

/** Los totales del servidor y, con un filtro, la suma de lo que se ve, aparte y con otro nombre
 *  (`filteredLine`). */
function totals(
  source: TradesSource,
  view: ViewId,
  rows: Columns | null,
  order: number[],
  count: number,
  filtered: boolean,
): string {
  const lines = totalsOf(source, view).map(totalLine)
  if (filtered && rows) {
    lines.push(
      totalLine(filteredLine(source, rows, order)),
      `<span class="muted" data-help="trades:filtered">${order.length.toLocaleString('en-US')} of ${count.toLocaleString('en-US')} rows</span>`,
    )
  }
  return `<span class="trades-totals">${lines.join('')}</span>`
}

const USDC = { unit: 'USDC', scale: 1, decimals: 2 }

/** Una línea de los totales: la cifra con el formato de su métrica o, sin cifra, "not available"
 *  con su motivo. Nunca una cifra que no venga del servidor. */
function totalLine(line: TotalLine): string {
  const help = line.metric ? `metric:${line.metric}` : (line.help ?? '')
  const { value } = line
  const shown =
    typeof value === 'number'
      ? line.metric
        ? formatMetricOf(line.metric, value)
        : formatNumber(value, USDC, true)
      : value === null
        ? '—'
        : `${value}${line.reason ? `: ${line.reason}` : ''}`
  const tone = totalToneOf(line)
  return `<span class="total" data-help="${escapeHtml(help)}">${escapeHtml(line.label)} <b class="value${tone ? ` ${tone}` : ''}">${escapeHtml(shown)}</b></span>`
}

/** La línea de la fila elegida: su número, si lo abierto no tiene cierre al que saltar, si sus
 *  dos fills caen en la misma vela del gráfico y si alguno no tiene vela en su marco. */
function pickLine(i: number, exit: FillRef | null, landed: Jumped | null): string {
  const row = `#${i + 1}`
  if (!landed) return `${row}: no chart to jump to`
  const parts = [row]
  if (landed.entry === null || (exit && landed.exit === null))
    parts.push(`a fill has no candle in ${landed.tf}`)
  if (!exit) parts.push('still open: only its entry')
  else if (landed.entry !== null && landed.entry === landed.exit)
    parts.push(`${SAME_CANDLE} (${landed.tf})`)
  return parts.join(' · ')
}

setHelp('trades:pick', {
  title: 'Selected row',
  text:
    'La fila elegida. Al pulsarla, el gráfico de precio salta a las velas de su entrada y de su ' +
    'salida, tal como las calcula el servidor, y las rodea con un anillo cian (también en los ' +
    'demás gráficos de precio, cada uno en su marco). "both fills in this candle": las dos caen en ' +
    'la misma vela de ese marco; en uno más fino se separan. "a fill has no candle": el catálogo ' +
    'no tiene esa vela en ese marco, y no hay a dónde saltar. Con el foco en la tabla, ↑ y ↓ ' +
    'eligen la de arriba o la de abajo.',
})
setHelp('trades:view:cycles', {
  title: 'Round trips',
  text:
    'Los ciclos del grid: cada compra con la venta del nivel de encima (o cada venta con la ' +
    'compra del de debajo). Lo que cobran todos juntos es el Grid profit, que da el servidor, ' +
    'nunca la suma de estas filas.',
  glossary: 'Round trips y Unpaired lots',
})
setHelp('trades:view:lots', {
  title: 'Unpaired lots',
  text:
    'Los lotes que no encontraron pareja en el nivel vecino: los cerró el stop, el fin de datos ' +
    'o la liquidación, o siguen abiertos. Hacen el Inventory PnL y, si hubo liquidación, la ' +
    'Liquidation loss; los dos los da el servidor, nunca la suma de estas filas (la de los ' +
    'liquidados no incluye lo que la liquidación se queda o devuelve aparte).',
  glossary: 'Round trips y Unpaired lots',
})
setHelp('trades:view:positions', {
  title: 'Position history',
  text:
    'Las posiciones del run, de plano a plano: abrir y volver a cero (trades.parquet). Con todas ' +
    'cerradas, su Net PnL y su funding suman los del run; aun así, los totales los da el servidor.',
  glossary: 'Position history',
})
setHelp('trades:side', {
  title: 'Side',
  text: 'Filtra por lado: largos (long) o cortos (short). Los totales no cambian; lo que se ve, aparte, en "Filtered net PnL".',
})
setHelp('trades:exit', {
  title: 'Exit kind',
  text:
    'Filtra los lotes por cómo se cerraron: stop, end of data (el fin de los datos), liquidation ' +
    'o open (siguen abiertos, valorados al último precio). Los totales no cambian.',
})
setHelp('trades:filtered', {
  title: 'Filtered net PnL',
  text:
    'La suma del Net PnL de las filas que deja el filtro. No es un total del run: los totales ' +
    'son los de su izquierda, que da el servidor y no cambian con el filtro. Si el reparto no ' +
    'cuadra o no se pudo comprobar, dice "not available" con el motivo, como los totales: con ' +
    'un filtro que no quita nada, sería la suma entera que ellos no dan.',
  glossary: 'Por qué no se suman las filas',
})
setHelp('trades:forfeit', {
  title: 'Liquidation forfeit',
  text:
    'Lo que la liquidación se queda o devuelve además de cerrar la posición a su precio. No ' +
    'tiene fila: va aquí, tal cual sale del cálculo, y se resta del Net PnL de las filas ' +
    'liquidadas para dar la Liquidation loss. Positivo: se quedó lo que quedaba del margen, y ' +
    'restarlo aumenta la pérdida. Negativo: a ese precio la pérdida pasaba del margen y se ' +
    'devuelve el exceso, y restarlo (restar un negativo es sumar) la reduce. Sin verde ni rojo: ' +
    'no es lo que ganas o pierdes, sino lo que se resta. Con 0 no sale. "not available": no se ' +
    'puede calcular, con su motivo.',
  glossary: 'Forfeit de la liquidación',
})
setHelp('trades:unbalanced', {
  title: 'Rows do not add up',
  text:
    'El reparto no cuadra: estas filas no suman el resultado del run, así que los totales dicen ' +
    '"not available" con el motivo, en vez de una cifra. Las filas se enseñan igual, para buscar ' +
    'el fallo.',
  glossary: 'Por qué no se suman las filas',
})
setHelp('trades:unchecked', {
  title: 'Rows not checked',
  text:
    'El reparto no se pudo comprobar: no se sabe si estas filas suman el resultado del run (por ' +
    'ejemplo, una liquidación en cross que se queda la cuenta entera, cuyo forfeit no se puede ' +
    'calcular). El motivo lo da el servidor. Los totales que no se pueden dar dicen "not ' +
    'available"; las filas se enseñan igual.',
  glossary: 'Por qué no se suman las filas',
})
setHelp('trades:unsplit', {
  title: 'Run cannot be split',
  text: 'El run no se deja repartir en ciclos y lotes; el motivo lo da el servidor.',
})
setHelp('trades:open', {
  title: 'Open positions',
  text:
    'Posiciones que siguen abiertas al final del run: sus filas no llevan su PnL no realizado, ' +
    'así que la tabla no suma el Net PnL. "unknown": el run no guarda si se cerraron.',
  glossary: 'Por qué no se suman las filas',
})
/** La ayuda de cada cabecera, por la clave de su columna (`columnsOf`): su título, su texto y,
 *  si la tiene, su entrada del glosario. */
const COLUMN_HELP: Record<string, [title: string, text: string, glossary?: string]> = {
  n: [
    '#',
    'El número de la fila en el orden de los datos: en Round trips y Unpaired lots, el orden en ' +
      'que se cerraron (los lotes abiertos, al final); en Position history, el de apertura. No ' +
      'cambia al ordenar ni al filtrar.',
  ],
  side: ['Side', 'Long, largo (compra primero); short, corto (vende primero).'],
  level: ['Level', 'El nivel del grid en que entró el lote, contando desde el más bajo (0).'],
  opened: [
    'Opened',
    'El instante del fill de entrada (en Position history, el primero), en UTC: el cierre de la ' +
      'barra en que se ejecutó.',
  ],
  closed: [
    'Closed',
    'El instante del fill de salida (en Position history, el que la deja a cero), en UTC; "open" ' +
      'si sigue abierta.',
  ],
  duration: ['Duration', 'De la entrada a la salida.'],
  qty: ['Qty', 'La cantidad, en BTC; en Position history, la mayor que llegó a tener.'],
  entry: ['Entry', 'El precio de entrada; en Position history, el medio de sus fills de entrada.'],
  exit: [
    'Exit',
    'El precio de salida: en un lote abierto, el último precio; en Position history, el medio de ' +
      'sus fills de salida.',
  ],
  exitKind: ['Exit kind', 'Cómo se cerró el lote: stop, end of data, liquidation u open.'],
  fees: [
    'Fees',
    'Las comisiones, en USDC: en un ciclo o un lote, las de su entrada y su salida; en Position ' +
      'history, las de todos los fills de la posición.',
  ],
  net: [
    'Net PnL',
    'Lo que ganó o perdió, en USDC, tras comisiones y deslizamiento. En Position history, ' +
      'también con su funding, y entre paréntesis, en % de la equity al abrir.',
  ],
  funding: ['Funding', 'El funding de la posición, en USDC: negativo si se pagó.'],
  slippage: ['Slippage', 'Lo que costó el deslizamiento, en USDC.'],
  mae: [
    'Adverse exc.',
    'Lo peor que llegó a ir antes de cerrarse (MAE), en USDC, solo por precio: sin comisiones, ' +
      'deslizamiento ni funding.',
    'MAE (máxima excursión adversa)',
  ],
  mfe: [
    'Favorable exc.',
    'Lo mejor que llegó a ir antes de cerrarse (MFE), en USDC, solo por precio: sin comisiones, ' +
      'deslizamiento ni funding.',
    'MFE (máxima excursión favorable)',
  ],
  liquidated: ['Liquidated', 'La posición la cerró una liquidación.'],
}
for (const [key, [title, text, glossary]] of Object.entries(COLUMN_HELP))
  setHelp(`trades:col:${key}`, {
    title,
    text: `${text} Pulsa la cabecera para ordenar (otra vez, al revés).`,
    glossary: glossary ?? null,
  })
