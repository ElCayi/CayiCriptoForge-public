// El TPO en el panel: qué periodo toca a cada marco, lo que manda la API como lo pinta el gráfico, y
// lo que dice la leyenda (las filas a la vista, el POC y la VA de cada vela y si su perfil está
// incompleto). Datos y nada más, sin DOM: la cuenta es del servidor (panel/tpo.py); el dibujo, de
// charts/lwc/tpo.ts.

import type { TpoData } from './api'
import type { Candle, TpoDrawing, TpoPocLine, TpoProfile } from './charts'
import { TPO_BESIDE_SHARE, WIDTH_SHARE } from './charts/tpo'
import { NO_QUOTE } from './format'
import type { Timeframe } from './timeframes'

/** El periodo de cada perfil, que se elige en sus ajustes: Auto lo
 *  decide el marco del gráfico (`autoPeriod`). */
export const TPO_PERIODS = ['auto', 'day', 'week', 'month'] as const
export type TpoPeriodSetting = (typeof TPO_PERIODS)[number]
export type TpoPeriod = Exclude<TpoPeriodSetting, 'auto'>

/** El periodo de Auto en el marco `tf`: de 1m a 15m, el día; de 30m a 4h, la semana; en 1d (y
 *  en 1w), el mes. */
export function autoPeriod(tf: Timeframe): TpoPeriod {
  if (tf === '1m' || tf === '5m' || tf === '15m') return 'day'
  if (tf === '30m' || tf === '1h' || tf === '4h') return 'week'
  return 'month'
}

/** El periodo de `setting` en el marco `tf`. */
export const periodIn = (setting: TpoPeriodSetting, tf: Timeframe): TpoPeriod =>
  setting === 'auto' ? autoPeriod(tf) : setting

/** Por qué un perfil no está completo: el run lo corta o le faltan tramos. */
export interface TpoGap {
  cut: boolean
  missing: number
}

/** El TPO de un gráfico, tal como lo mandó la API para `key` (su periodo y su fila). */
export interface TpoShown {
  key: string
  period: TpoPeriod
  profiles: TpoProfile[]
  /** Por qué no está completo cada perfil, en su orden; null, completo. */
  gaps: (TpoGap | null)[]
  pocs: TpoPocLine[]
  /** Las filas de los perfiles a la vista, de menor a mayor: las da el gráfico al pintar
   *  (onTpoRows); hasta entonces, las de todos. En `quote`, la moneda de cotización del
   *  instrumento (`quote_currency` de la API). */
  rows: number[]
  quote: string
  warnings: string[]
}

/** Lo que se pide a la API del TPO: el periodo, la fila (null: la de cada perfil), las uniones
 *  (joins.ts) y el mínimo de filas de una cola. */
export interface TpoRequest {
  period: TpoPeriod
  row: number | null
  joins: readonly number[]
  tailRows: number
}

/** Las uniones de los perfiles (joins.ts) como van en una petición: los instantes, en orden y
 *  separados por comas. Sirve también de clave: las mismas uniones, hechas en otro orden, piden lo
 *  mismo (`tpoKey`, `volumeKey`). */
export const joinsParam = (joins: readonly number[]) => [...joins].sort((a, b) => a - b).join(',')

/** La clave de lo que se pide a la API: lo de `TpoRequest`. */
export const tpoKey = (r: TpoRequest) =>
  `${r.period}|${r.row ?? 'auto'}|${joinsParam(r.joins)}|${r.tailRows}`

/** Lo que manda la API (`data`, pedido con `key`), como lo usan el gráfico y la leyenda. */
export function tpoShown(data: TpoData, key: string): TpoShown {
  const profiles = data.profiles.map(
    (p): TpoProfile => ({
      start: p.start,
      end: p.end,
      until: Math.min(p.end, data.end),
      row: p.row,
      base: p.base,
      rows: p.rows,
      poc: p.poc,
      val: p.val,
      vah: p.vah,
      openRow: p.open_row,
      closeRow: p.close_row,
      slots: p.slots,
      complete: !p.cut && p.missing === 0,
      marks: p.marks,
      joined: p.joined,
      ib: p.ib,
      singles: p.singles,
      tails: p.tails,
    }),
  )
  return {
    key,
    period: data.period,
    profiles,
    gaps: gapsOf(data.profiles),
    pocs: pocLinesOf(data.pocs),
    rows: distinct(profiles.map((p) => p.row)),
    quote: data.quote_currency ?? NO_QUOTE,
    warnings: data.warnings,
  }
}

/** Por qué no está completo cada perfil de los que manda la API (del TPO o de volumen), en su
 *  orden; null, completo. */
export const gapsOf = (profiles: readonly TpoGap[]): (TpoGap | null)[] =>
  profiles.map((p) => (p.cut || p.missing ? { cut: p.cut, missing: p.missing } : null))

/** Los POC prolongados que manda la API (del TPO o de volumen), como los pinta el gráfico. */
export const pocLinesOf = (pocs: TpoData['pocs']): TpoPocLine[] =>
  pocs.start.map((_, i) => ({
    from: pocs.end[i],
    to: pocs.touched[i],
    price: pocs.price[i],
    row: pocs.row[i],
  }))

/** Lo que se enciende y se apaga del TPO en sus ajustes: los POC prolongados (`naked`), el IB, los
 *  single prints y las colas. */
export interface TpoParts {
  naked: boolean
  ib: boolean
  singles: boolean
  tails: boolean
}

/** Lo que pinta el gráfico de `tpo`: sus POC prolongados, solo con `naked`, y el IB, los single
 *  prints y las colas, si están encendidos; nada si está oculto (`visible` a false). `beside`: con
 *  el perfil de volumen a la vista, el TPO ocupa menos de su periodo, a la izquierda, y deja la
 *  derecha al de volumen. */
export const tpoDrawing = (
  tpo: TpoShown,
  visible: boolean,
  parts: TpoParts,
  beside = false,
): TpoDrawing => ({
  profiles: tpo.profiles,
  pocs: parts.naked ? tpo.pocs : [],
  visible,
  width: beside ? TPO_BESIDE_SHARE : WIDTH_SHARE,
  ib: parts.ib,
  singles: parts.singles,
  tails: parts.tails,
  days: tpo.period === 'day',
})

/** Un TPO sin perfiles, mientras llega el primero: las velas ya en gris si `visible`. */
export const emptyTpoDrawing = (visible: boolean): TpoDrawing => ({
  profiles: [],
  pocs: [],
  visible,
  width: 0,
  ib: false,
  singles: false,
  tails: false,
  days: false,
})

/** Los números distintos de `values`, de menor a mayor. */
export const distinct = (values: number[]) => [...new Set(values)].sort((a, b) => a - b)

/** "20 USDT" o, con filas distintas, "10–20 USDT" (de la menor a la mayor), en `quote`, la moneda
 *  de cotización del instrumento. */
export function rowsText(rows: number[], quote: string): string {
  if (rows.length === 0) return ''
  const amount = (n: number) => n.toLocaleString('en-US', { maximumFractionDigits: 6 })
  const [low, high] = [rows[0], rows[rows.length - 1]]
  return low === high ? `${amount(low)} ${quote}` : `${amount(low)}–${amount(high)} ${quote}`
}

/** Lo que mira profileAt de un perfil, del TPO o de volumen: su apertura y su cierre. */
type TpoProfileSpan = Pick<TpoProfile, 'start' | 'end'>

/** El índice del perfil de `profiles` (en orden) cuyo periodo contiene el instante `time`, o -1.
 *  Del TPO o de volumen. */
export function profileAt(profiles: readonly TpoProfileSpan[], time: number): number {
  let lo = 0
  let hi = profiles.length - 1
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    if (profiles[mid].end <= time) lo = mid + 1
    else if (profiles[mid].start > time) hi = mid - 1
    else return mid
  }
  return -1
}

/** El POC (el borde de abajo de su fila) y la Value Area (del borde de abajo de su fila más baja
 *  al de arriba de la más alta) del perfil de cada vela de `candles` (el de su apertura); null en
 *  una vela sin perfil. */
export function tpoLevels(
  candles: Candle[],
  profiles: readonly Pick<TpoProfile, 'start' | 'end' | 'row' | 'base' | 'poc' | 'val' | 'vah'>[],
) {
  const poc: (number | null)[] = []
  const low: (number | null)[] = []
  const high: (number | null)[] = []
  for (const c of candles) {
    const p = profiles[profileAt(profiles, c.time)]
    const levels = p ? profileLevels(p) : null
    poc.push(levels?.poc ?? null)
    low.push(levels?.low ?? null)
    high.push(levels?.high ?? null)
  }
  return { poc, low, high }
}

/** El POC (el borde de abajo de su fila) y la Value Area (del borde de abajo de su fila más baja
 *  al de arriba de la más alta) de un perfil, del TPO o de volumen, en precio. */
export const profileLevels = (p: Pick<TpoProfile, 'row' | 'base' | 'poc' | 'val' | 'vah'>) => ({
  poc: (p.base + p.poc) * p.row,
  low: (p.base + p.val) * p.row,
  high: (p.base + p.vah + 1) * p.row,
})

/** Cómo se llama un perfil en sus avisos de la leyenda y en qué se cuentan sus huecos. */
interface NoteNames {
  /** "TPO": "TPO: <aviso de la API>", sin perfil. */
  name: string
  /** "Partial TPO profile": "Partial TPO profile: cut by the run, …", incompleto. */
  partial: string
  /** Lo que falta, en singular y en plural: "half hour" y "half hours". */
  unit: [string, string]
}

/** Lo que dice la leyenda del perfil de la vela `time` de `shown` (del TPO o de volumen) si no está
 *  completo: "<partial>: cut by the run, 3 <unit> without data". Sin perfil, por qué, si la API lo
 *  dijo. Null si está completo o no hay nada que decir. */
export function partialNote(
  shown: Pick<TpoShown, 'gaps' | 'warnings'> & { profiles: readonly TpoProfileSpan[] },
  time: number,
  names: NoteNames,
): string | null {
  const at = profileAt(shown.profiles, time)
  if (at < 0) return shown.warnings.length ? `${names.name}: ${shown.warnings.join('; ')}` : null
  const gap = shown.gaps[at]
  if (!gap) return null
  const [one, many] = names.unit
  const parts = [
    ...(gap.cut ? ['cut by the run'] : []),
    ...(gap.missing ? [`${gap.missing} ${gap.missing === 1 ? one : many} without data`] : []),
  ]
  return `${names.partial}: ${parts.join(', ')}`
}

/** Lo que dice la leyenda del perfil TPO de la vela `time` si no está completo: "Partial TPO
 *  profile: cut by the run, 3 half hours without data". Sin perfil, por qué, si la API lo dijo (el
 *  catálogo no tiene 30m ahí). Null si está completo o no hay nada que decir. */
export const tpoNote = (tpo: TpoShown | null, time: number): string | null =>
  tpo &&
  partialNote(tpo, time, {
    name: 'TPO',
    partial: 'Partial TPO profile',
    unit: ['half hour', 'half hours'],
  })
