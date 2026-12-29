// Lo que enseña el panel de trades, sin DOM: sus tres vistas (Round trips y Unpaired lots en un
// run de rejilla, Position history en los demás), sus columnas, sus totales, sus avisos y a qué
// fills apunta cada fila. Los totales salen siempre del servidor (`summary` de /grid, las métricas
// del run), nunca de sumar filas: la suma de los lotes liquidados no da la pérdida por liquidación
// (le falta el forfeit) y taparía con un número un reparto que no cuadra (MC run 27; Pie-a, Cayi,
// 2026-11-23). Si se filtra, la suma de lo que se ve va aparte, como "Filtered net PnL".

import type { Columns, GridData, GridSummary } from './api'
import { formatIso, formatNumber, type NumberSpec } from './format'
import type { FillRef } from './shown'
import type { Column } from './vtable'

/** Las vistas: los ciclos y los lotes sin pareja de un grid, y las posiciones de los demás runs
 *  (trades.parquet). Nombres de Cayi (Nm-1 y Nm-2, 2026-11-23). */
export type ViewId = 'cycles' | 'lots' | 'positions'
export const VIEW_LABELS: Record<ViewId, string> = {
  cycles: 'Round trips',
  lots: 'Unpaired lots',
  positions: 'Position history',
}

/** De dónde salen las filas: el reparto de un grid, o trades.parquet con lo que dice el run. */
export type TradesSource =
  | { kind: 'grid'; grid: GridData }
  | {
      kind: 'positions'
      table: Columns
      /** `open_positions` del run: null, no se sabe. */
      openPositions: number | null
      /** Las métricas del run, de donde salen sus totales (net_pnl, funding). */
      metrics: Record<string, unknown>
    }

/** Las vistas de una fuente, en el orden de sus pestañas. */
export const viewsOf = (source: TradesSource): ViewId[] =>
  source.kind === 'grid' ? ['cycles', 'lots'] : ['positions']

/** Si el run es una rejilla, por sus métricas: la ficha trae el Breakdown check (grid_pnl.shown),
 *  se deje repartir o no. */
export const isGridRun = (metrics: Record<string, unknown>): boolean =>
  'grid_breakdown_check' in metrics

/** La vista a la que lleva el enlace de la línea de la liquidación de la ficha, por las métricas
 *  del run, sin pedir /grid: Unpaired lots en una rejilla, donde están la Liquidation loss y el
 *  forfeit, y Position history en los demás. Es la de `firstViewOf` en un liquidado. */
export const liquidationViewOf = (metrics: Record<string, unknown>): ViewId =>
  isGridRun(metrics) ? 'lots' : 'positions'

/** La vista con que se abre un run: la primera de sus pestañas salvo en un grid liquidado, que
 *  abre en los lotes, donde están la Liquidation loss y el forfeit (Fo-2-a, Cayi, 2026-11-24: no
 *  encontraba el forfeit). Lo dice el servidor: `summary` de /grid trae `liquidation_loss` solo si
 *  hubo liquidación, también sin cifra ("not available"). */
export function firstViewOf(source: TradesSource): ViewId {
  if (source.kind === 'grid' && 'liquidation_loss' in source.grid.summary) return 'lots'
  return viewsOf(source)[0]
}

/** La tabla de una vista; null si el run no se deja repartir. */
export function tableOf(source: TradesSource, view: ViewId): Columns | null {
  if (source.kind === 'positions') return source.table
  return view === 'lots' ? source.grid.lots : source.grid.cycles
}

/** Cuántas filas tiene una tabla por columnas. */
export const rowCount = (table: Columns | null): number =>
  table ? (Object.values(table)[0]?.length ?? 0) : 0

/** Lo que dice un total cuando el servidor no da cifra. */
export const NOT_AVAILABLE = 'not available'

/** Una línea de los totales: una métrica del run (`metric`, con su formato y su ayuda) o una
 *  línea propia del panel (`help`). `value`: la cifra, o un texto ("not available") con su motivo
 *  en `reason`. */
export interface TotalLine {
  label: string
  metric?: string
  help?: string
  value: number | string | null
  reason?: string | null
  /** Sin el verde ni el rojo de ganar y perder: la cifra no es un resultado (el forfeit). */
  neutral?: boolean
}

/** El tono de la cifra de una línea de los totales (la clase de su valor, style.css): "pos" o
 *  "neg" si se gana o se pierde; ninguno con 0 o en una línea `neutral` (el forfeit, que no es lo
 *  que se gana o se pierde, sino lo que se resta); "unavailable" sin cifra. */
export function totalToneOf(line: Pick<TotalLine, 'value' | 'neutral'>): string {
  if (typeof line.value !== 'number') return 'unavailable'
  return line.neutral ? '' : toneOf(line.value)
}

/** Las dos redacciones del rótulo de la línea del forfeit: la cifra va
 *  cruda, con el signo del cálculo (positiva si la liquidación se queda margen), y el rótulo dice
 *  cómo se usa, con cualquier signo: se resta de las filas liquidadas (no de todas: la tabla trae
 *  también las de Inventory PnL) para dar la Liquidation loss, así que una negativa suma. */
export const FORFEIT_LABELS = {
  formula: 'Forfeit (liquidated rows − forfeit = Liquidation loss)',
  words: 'Forfeit, subtracted from the liquidated rows (a negative one adds)',
} as const

/** El rótulo puesto: el de la fórmula (Fr-1, Cayi, 2026-11-24: se queda el construido). */
export const FORFEIT_LABEL: string = FORFEIT_LABELS.formula

/** La línea del forfeit: su valor tal cual, sin el verde ni el rojo (no es lo que se gana o se
 *  pierde, sino lo que se resta). Sin liquidación (sin la clave), ninguna; con forfeit 0, tampoco
 *  (Fz-0-a, Cayi, 2026-11-23: las filas ya suman la pérdida entera). Si no se puede calcular (null
 *  o "not available"), sale siempre, sin cifra y con su motivo. Se lee el valor de `forfeit`,
 *  nunca se deduce de `status`. */
export function forfeitLine(summary: GridSummary): TotalLine | null {
  if (!('forfeit' in summary) || summary.forfeit === undefined) return null
  const forfeit = summary.forfeit
  const line = { label: FORFEIT_LABEL, help: 'trades:forfeit', neutral: true }
  if (typeof forfeit === 'number') return forfeit === 0 ? null : { ...line, value: forfeit }
  return {
    ...line,
    value: NOT_AVAILABLE,
    reason: forfeit === null ? (summary.reason ?? 'it cannot be computed') : summary.reason,
  }
}

/** Una cifra del resumen del grid: "not available" lleva el motivo del reparto. */
const gridTotal = (summary: GridSummary, metric: keyof GridSummary, label: string): TotalLine => {
  const value = summary[metric] as number | string | null
  return {
    label,
    metric,
    value,
    reason: typeof value === 'number' ? null : summary.reason,
  }
}

/** Los totales de una vista, del servidor: Grid profit para los ciclos; Inventory PnL, Liquidation
 *  loss (si hubo) y el forfeit para los lotes; Net PnL y Net funding del run para las posiciones. */
export function totalsOf(source: TradesSource, view: ViewId): TotalLine[] {
  if (source.kind === 'positions') {
    const metric = (key: string, label: string): TotalLine => {
      const value = source.metrics[key]
      return { label, metric: key, value: typeof value === 'number' ? value : null }
    }
    return [metric('net_pnl', 'Net PnL'), metric('funding', 'Net funding')]
  }
  const { summary } = source.grid
  if (view === 'cycles') return [gridTotal(summary, 'grid_profit', 'Grid profit')]
  const lines = [gridTotal(summary, 'inventory_pnl', 'Inventory PnL')]
  if ('liquidation_loss' in summary)
    lines.push(gridTotal(summary, 'liquidation_loss', 'Liquidation loss'))
  const forfeit = forfeitLine(summary)
  if (forfeit) lines.push(forfeit)
  return lines
}

/** El aviso fijo cuando el reparto no cuadra (Pie-a): las filas se enseñan normales y el total
 *  dice "not available". */
export const UNBALANCED = "These rows do not add up to the run's result"
/** El aviso cuando el reparto no se pudo comprobar ("unchecked"; por ejemplo, la cross que se queda
 *  la cuenta entera): no se sabe si cuadra, así que no se dice que no cuadre. Va con su motivo. */
export const UNCHECKED = "These rows could not be checked against the run's result"

/** Un aviso fijo sobre las filas, con la clave de su ayuda. */
export interface Notice {
  text: string
  help: string
}

/** Los avisos de una vista, encima de las filas: el reparto que no cuadra (Pie-a), el que no se
 *  pudo comprobar, el que no se puede hacer (sin filas) y las posiciones que siguen abiertas al
 *  final, que no llevan su no realizado. */
export function noticesOf(source: TradesSource, view: ViewId): Notice[] {
  if (source.kind === 'grid') {
    const { summary } = source.grid
    if (!tableOf(source, view))
      return [{ text: `This run cannot be split: ${summary.reason}`, help: 'trades:unsplit' }]
    if (summary.status === 'ok') return []
    if (summary.status === 'unchecked')
      return [{ text: `${UNCHECKED}: ${summary.reason}`, help: 'trades:unchecked' }]
    return [{ text: UNBALANCED, help: 'trades:unbalanced' }]
  }
  const open = source.openPositions
  if (open === null)
    return [
      { text: 'Open positions unknown: the rows may not add up to Net PnL', help: 'trades:open' },
    ]
  if (open > 0)
    return [
      {
        text: `${open} open position${open === 1 ? '' : 's'}: the rows do not add up to Net PnL`,
        help: 'trades:open',
      },
    ]
  return []
}

/** Lo que se filtra: el lado y, en los lotes, cómo se cerró. 'all', sin filtro. */
export interface Filters {
  side: 'all' | 'long' | 'short'
  exit: string
}
export const NO_FILTERS: Filters = { side: 'all', exit: 'all' }
export const isFiltered = (f: Filters): boolean => f.side !== 'all' || f.exit !== 'all'

/** Las filas de `table` que pasan `filters` (el de Exit kind, solo si la tabla lo tiene). */
export function keepRow(table: Columns, filters: Filters): (i: number) => boolean {
  const side = table.side
  const exit = table.exit
  return (i) =>
    (filters.side === 'all' || side?.[i] === filters.side) &&
    (filters.exit === 'all' || !exit || exit[i] === filters.exit)
}

/** Cómo se cierra un lote sin pareja (`exit`), en el orden de grid_pnl.py (STOP, END_OF_DATA,
 *  LIQUIDATION, OPEN); trades.test.mjs lo compara con ese archivo. */
export const LOT_EXITS = ['stop', 'end of data', 'liquidation', 'open']

/** Las salidas de los lotes que hay en `table`, para el filtro: las conocidas en el orden de
 *  `LOT_EXITS` y, detrás, las que traiga el servidor y no estén en la lista, para que ninguna se
 *  quede sin filtro. */
export function exitKinds(table: Columns): string[] {
  const seen = new Set((table.exit ?? []).map(String))
  const known = LOT_EXITS.filter((k) => seen.has(k))
  return [...known, ...[...seen].filter((k) => !LOT_EXITS.includes(k))]
}

/** La suma del Net PnL de las filas `order` de `table`: lo que se ve con un filtro, que va aparte
 *  de los totales ("Filtered net PnL") y nunca como ellos. null si alguna no tiene cifra. Suma en
 *  el orden de la tabla, no en el de la vista: así no cambia en su último bit al ordenar, y es la
 *  misma que da la API (`filtered` de /trades, panel/tradesview.py). */
export function filteredNet(table: Columns, order: number[]): number | null {
  const net = table.net_pnl
  let sum = 0
  for (const i of [...order].sort((a, b) => a - b)) {
    const v = net?.[i]
    if (typeof v !== 'number') return null
    sum += v
  }
  return sum
}

/** La línea "Filtered net PnL": la suma del Net PnL de las filas `order` de `table`, lo que se ve
 *  con un filtro, aparte de los totales. Si el reparto del grid no cuadra o no se pudo comprobar
 *  (`status` no es "ok"), "not available" con su motivo, como los totales (Pie-a): un filtro que
 *  no quita nada enseñaría la suma que se negó a dar. */
export function filteredLine(source: TradesSource, table: Columns, order: number[]): TotalLine {
  const line = { label: 'Filtered net PnL', help: 'trades:filtered' }
  if (source.kind === 'grid' && source.grid.summary.status !== 'ok')
    return { ...line, value: NOT_AVAILABLE, reason: source.grid.summary.reason }
  const sum = filteredNet(table, order)
  return {
    ...line,
    value: sum ?? NOT_AVAILABLE,
    reason: sum === null ? 'some visible row has no Net PnL' : null,
  }
}

/** A qué fills apunta la fila `i`: en un grid, sus posiciones en fills.parquet (`entry_fill` y
 *  `exit_fill`, que /chart manda con cada fill); en Position history, sus instantes (`opened` y
 *  `closed_at`, el `ts_event` de sus fills). El cierre, null en lo que sigue abierto. */
export function fillRefsOf(
  source: TradesSource,
  view: ViewId,
  i: number,
): { entry: FillRef; exit: FillRef | null } | null {
  const table = tableOf(source, view)
  if (!table) return null
  if (source.kind === 'grid') {
    const entry = table.entry_fill?.[i]
    const exit = table.exit_fill?.[i]
    if (typeof entry !== 'number') return null
    return { entry: { fill: entry }, exit: typeof exit === 'number' ? { fill: exit } : null }
  }
  const opened = table.opened?.[i]
  const closed = table.closed_at?.[i]
  if (typeof opened !== 'number') return null
  return { entry: { ts: opened }, exit: typeof closed === 'number' ? { ts: closed } : null }
}

const USDC: NumberSpec = { unit: '', scale: 1, decimals: 2 }
const BTC: NumberSpec = { unit: '', scale: 1, decimals: 5 }
const PCT: NumberSpec = { unit: '%', scale: 100, decimals: 2 }
/** El nivel del grid, un entero. */
const INTEGER: NumberSpec = { unit: '', scale: 1, decimals: 0 }

/** Un instante en ms UTC, como la ficha: '2026-11-10 14:00'. */
export const formatMs = (ms: number): string => formatIso(new Date(ms).toISOString())

/** Lo que dura algo de `ms` milisegundos, corto: '45m', '3h 20m', '9d 4h'. */
export function formatDuration(ms: number): string {
  const minutes = Math.round(ms / 60000)
  if (minutes < 60) return `${minutes}m`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return minutes % 60 ? `${hours}h ${minutes % 60}m` : `${hours}h`
  const days = Math.floor(hours / 24)
  return hours % 24 ? `${days}d ${hours % 24}h` : `${days}d`
}

/** La clase de una cifra con signo: verde lo que gana, rojo lo que pierde. */
const toneOf = (v: unknown): string =>
  typeof v === 'number' && v !== 0 ? (v > 0 ? 'pos' : 'neg') : ''

/** Las columnas de una vista (el primer juego de MC run 27, punto 2). Lo que falta, '—'.
 *
 *  Se definen todas una vez y cada vista, al final, enumera las suyas en su orden. */
export function columnsOf(view: ViewId, table: Columns): Column[] {
  const numberAt = (field: string, i: number): number | null => {
    const v = table[field]?.[i]
    return typeof v === 'number' ? v : null
  }
  const byNumber = (field: string) => (i: number) => numberAt(field, i)
  const toneBy = (field: string) => (i: number) => toneOf(numberAt(field, i))
  const sideAt = (i: number) => String(table.side?.[i] ?? '')
  const exitKindAt = (i: number) => table.exit?.[i]
  const isLiquidated = (i: number) => table.liquidated?.[i] === true
  const durationOf = (i: number) => {
    const [opened, closed] = [numberAt('opened', i), numberAt('closed_at', i)]
    return opened === null || closed === null ? null : closed - opened
  }
  const col = (c: Omit<Column, 'help'>): Column => ({ ...c, help: `trades:col:${c.key}` })
  /** Una columna con la cifra de `field`, a la derecha, que ordena por ella. */
  const amount = (
    key: string,
    label: string,
    field: string,
    spec: NumberSpec,
    width: number,
    signed = false,
  ): Column =>
    col({
      key,
      label,
      text: (i) => {
        const v = numberAt(field, i)
        return v === null ? '—' : formatNumber(v, spec, signed)
      },
      sort: byNumber(field),
      width,
      numeric: true,
    })
  /** Una columna con el instante de `field`; sin él, la fila sigue abierta. */
  const instant = (key: string, label: string, field: string): Column =>
    col({
      key,
      label,
      text: (i) => {
        const v = numberAt(field, i)
        return v === null ? 'open' : formatMs(v)
      },
      sort: byNumber(field),
      width: 17,
    })

  const number = col({
    key: 'n',
    label: '#',
    text: (i) => String(i + 1),
    sort: (i) => i,
    width: 6,
    numeric: true,
  })
  const side = col({
    key: 'side',
    label: 'Side',
    text: (i) => sideAt(i).replace(/^./, (c) => c.toUpperCase()),
    tone: (i) => (sideAt(i) === 'long' ? 'pos' : sideAt(i) === 'short' ? 'neg' : ''),
    sort: sideAt,
    width: 6,
  })
  const level = amount('level', 'Level', 'level', INTEGER, 6)
  const opened = instant('opened', 'Opened', 'opened')
  const closed = instant('closed', 'Closed', 'closed_at')
  const duration = col({
    key: 'duration',
    label: 'Duration',
    text: (i) => {
      const d = durationOf(i)
      return d === null ? '—' : formatDuration(d)
    },
    sort: durationOf,
    width: 9,
    numeric: true,
  })
  const qty = amount('qty', 'Qty', 'quantity', BTC, 10)
  const entry = amount('entry', 'Entry', 'entry_px', USDC, 11)
  const exit = amount('exit', 'Exit', 'exit_px', USDC, 11)
  const exitKind = col({
    key: 'exitKind',
    label: 'Exit kind',
    text: (i) => String(exitKindAt(i) ?? '—'),
    tone: (i) => (exitKindAt(i) === 'liquidation' ? 'neg' : ''),
    sort: (i) => String(exitKindAt(i) ?? ''),
    width: 12,
  })
  const fees = amount('fees', 'Fees', 'commissions', USDC, 9)
  const net = { ...amount('net', 'Net PnL', 'net_pnl', USDC, 10, true), tone: toneBy('net_pnl') }

  if (view === 'cycles')
    return [number, side, opened, closed, duration, qty, entry, exit, fees, net]
  if (view === 'lots')
    return [number, side, level, opened, closed, duration, qty, entry, exit, exitKind, fees, net]
  // Position history: el Net PnL lleva también su rentabilidad, y hay funding, deslizamiento y
  // MAE/MFE (trades.parquet). Liquidated va tras Side: al final, con 14 columnas, quedaba fuera
  // de la vista y había que desplazarse para verla.
  const netWithReturn: Column = {
    ...net,
    text: (i) => {
      const v = numberAt('net_pnl', i)
      const r = numberAt('net_return', i)
      if (v === null) return '—'
      const pct = r === null ? '' : ` (${formatNumber(r, PCT, true)})`
      return `${formatNumber(v, USDC, true)}${pct}`
    },
    width: 21,
  }
  const funding = {
    ...amount('funding', 'Funding', 'funding', USDC, 10, true),
    tone: toneBy('funding'),
  }
  const liquidated = col({
    key: 'liquidated',
    label: 'Liquidated',
    text: (i) => (isLiquidated(i) ? 'liquidated' : ''),
    tone: () => 'neg',
    sort: (i) => (isLiquidated(i) ? 1 : 0),
    width: 10,
  })
  return [
    number,
    side,
    liquidated,
    opened,
    closed,
    qty,
    entry,
    exit,
    netWithReturn,
    funding,
    fees,
    amount('slippage', 'Slippage', 'slippage', USDC, 9),
    amount('mae', 'Adverse exc.', 'mae', USDC, 12, true),
    amount('mfe', 'Favorable exc.', 'mfe', USDC, 14, true),
  ]
}

/** El orden de fábrica: por cierre, el más reciente arriba (como TradingView); lo abierto, más
 *  arriba aún. */
export const DEFAULT_SORT = { key: 'closed', dir: -1 as 1 | -1 }
