// Lo que dice un enlace al panel: los marcos de sus gráficos (`?run=…&charts=1h,4h`) y el tramo de
// tiempo (`&view=2026-11-10T14:00,2026-11-12T08:00`), de lo que enseña el gráfico principal al
// texto que copia Alt+V, y de ese texto a la vista que pone al abrir el enlace. Puro: sin la
// librería ni el DOM.
//
// Convención: `desde` es la apertura de la primera vela del tramo y `hasta`, el cierre de la
// última, en UTC y a minutos; el tramo es [desde, hasta), sin marco, así que vale igual en otro
// marco. Las velas del panel van con su apertura (chart.py): en 1h, `14:00,17:00` son las velas de
// las 14:00, 15:00 y 16:00. Copiar y abrir da el mismo tramo, vela a vela, también en el borde del
// run: el vacío a la vista cuenta como velas a paso fijo.

import type { BarRange } from './charts'
import { spanView } from './charts/range'
import { positionOf, type TimeAxis, timeAt } from './charts/timeaxis'
import { TIMEFRAMES, type Timeframe } from './timeframes'

/** Los marcos de los gráficos de `?charts=` (`text`), uno por gráfico, del principal en adelante,
 *  hasta `max`; null si no hay o no se entiende. Los enlaces de antes de Hd-19 traen 'bar' en los
 *  que seguían la barra, con el marco de esta en `?tf=` (`tf`): se leen como ese, así que se abren
 *  como se veían. Un 'bar' sin un `tf` que se entienda no se entiende. */
export function chartsFromUrl(
  text: string | null,
  tf: string | null,
  max: number,
): Timeframe[] | null {
  const asTf = (t: string | null) => TIMEFRAMES.find((name) => name === t)
  const list = (text?.split(',') ?? []).map((t) => asTf(t === 'bar' ? tf : t))
  const all = list.filter((t) => t !== undefined)
  return all.length && all.length === list.length && all.length <= max ? all : null
}

/** Un tramo de tiempo, en segundos UTC: de `from` (incluido) a `to` (sin incluir). */
export interface TimeSpan {
  from: number
  to: number
}

const MINUTE = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})Z?$/

/** Escribe el instante `s` (segundos UTC) en ISO UTC a minutos: '2026-11-10T14:00'. */
export const formatMinute = (s: number) => new Date(s * 1000).toISOString().slice(0, 16)

/** Lee un instante escrito como formatMinute (con una Z al final, también); null si no lo es o
 *  no existe (un 31 de abril). */
export function parseMinute(text: string): number | null {
  const m = MINUTE.exec(text)
  if (!m) return null
  const [year, month, day, hour, minute] = m.slice(1).map(Number)
  const s = Date.UTC(year, month - 1, day, hour, minute) / 1000
  // Date.UTC acepta fuera de rango y se pasa al mes o al día siguiente.
  return formatMinute(s) === text.replace(/Z$/, '') ? s : null
}

/** Escribe `span` como va en `view=`. */
export const formatView = (span: TimeSpan) => `${formatMinute(span.from)},${formatMinute(span.to)}`

/** Lee el `view=` de un enlace; null si no se entiende o `hasta` no va después de `desde`. */
export function parseView(text: string): TimeSpan | null {
  const parts = text.split(',')
  if (parts.length !== 2) return null
  const [from, to] = parts.map(parseMinute)
  return from !== null && to !== null && from < to ? { from, to } : null
}

/** Las velas que se ven con la vista `range`, como tramo: las que enseñan más de la mitad, y más
 *  allá de los datos, las que habría a paso fijo (el vacío a la vista). Null sin velas. */
export function visibleSpan(axis: TimeAxis, range: BarRange): TimeSpan | null {
  // La vista llega media vela más allá de `range`: se ve más de media vela de la que tiene su
  // centro dentro.
  const first = Math.floor(range.from - 0.5) + 1
  const end = Math.max(Math.ceil(range.to + 0.5) - 1, first)
  // La apertura de la vela k es el instante de su borde izquierdo; fuera de los datos, extrapolado.
  const from = timeAt(axis, first - 0.5)
  const opening = timeAt(axis, end - 0.5)
  return from === null || opening === null ? null : { from, to: opening + axis.step }
}

/** `span` recortado a las velas de `axis`, de la apertura de la primera al cierre de la última;
 *  null si cae entero fuera (o no hay velas). Al abrir un enlace solo dice si cae entero fuera:
 *  el vacío que traiga se enseña (D3-b). */
export function clipToRun({ times, step }: TimeAxis, span: TimeSpan): TimeSpan | null {
  if (!times.length) return null
  const start = times[0]
  const end = times[times.length - 1] + step
  if (span.to <= start || span.from >= end) return null
  return { from: Math.max(span.from, start), to: Math.min(span.to, end) }
}

/** La vista que enseña de lado a lado las velas que toca `span` (una que solo roza por dentro,
 *  entera), como tras Ctrl+arrastrar: 5 velas como mínimo (spanView). Null sin velas. */
export function spanRange(axis: TimeAxis, span: TimeSpan): BarRange | null {
  const left = positionOf(axis, span.from)
  const right = positionOf(axis, span.to)
  if (left === null || right === null) return null
  // Los bordes de las velas están en k - 0,5.
  return spanView({ from: Math.floor(left + 0.5) - 0.5, to: Math.ceil(right - 0.5) + 0.5 })
}
