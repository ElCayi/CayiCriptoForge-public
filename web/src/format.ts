// Cómo se escriben números y fechas en el panel: en inglés de EE. UU. (5,950.91 USDC, +5.90%) y
// en UTC. El formato de cada métrica lo dice el servidor (backtest/metric_help.py, que lo repite en
// Python para el informe HTML); aquí solo se aplica.

import type { MetricInfo } from './api'

/** Cómo se enseña un número: por `scale`, con `decimals` fijos y seguido de `unit`. */
export interface NumberSpec {
  unit: string
  scale: number
  decimals: number
}

/** Unidades que van pegadas al número (5.90%, 1.40×); las demás, tras un espacio que no se parte. */
const ATTACHED_UNITS = ['%', '×']
const ISO_TIME = /^\d{4}-\d\d-\d\dT\d\d:\d\d/
const HAS_TIME = /\d\d:\d\d/
const HAS_ZONE = /(Z|[+-]\d\d:?\d\d)$/i

/** '2026-01-01T02:00:00+02:00' → '2026-01-01 00:00' (UTC, sin segundos). Una hora sin zona se toma
 *  como UTC, y lo que no se entienda como fecha se devuelve tal cual. */
export function formatIso(iso: string): string {
  const date = new Date(HAS_TIME.test(iso) && !HAS_ZONE.test(iso) ? `${iso}Z` : iso)
  return Number.isNaN(date.getTime()) ? iso : date.toISOString().slice(0, 16).replace('T', ' ')
}

const WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']

/** El día de la semana (UTC) de un instante en segundos: 'Mon'. */
export const weekday = (s: number) => WEEKDAYS[new Date(s * 1000).getUTCDay()]

/** Un instante en segundos UTC con su día de la semana: 'Mon 2026-11-09 14:00'. */
export const formatSeconds = (s: number) =>
  `${weekday(s)} ${formatIso(new Date(s * 1000).toISOString())}`

/** Un instante en milisegundos, en ISO 8601 UTC y sin milésimas si son cero:
 *  '2026-11-09T14:00:00Z'. Para el texto que lee un programa. */
export const isoUtc = (ms: number) => new Date(ms).toISOString().replace('.000Z', 'Z')

const numberFormats = new Map<string, Intl.NumberFormat>()

function numberFormat(options: Intl.NumberFormatOptions): Intl.NumberFormat {
  const key = JSON.stringify(options)
  let format = numberFormats.get(key)
  if (!format) {
    format = new Intl.NumberFormat('en-US', options)
    numberFormats.set(key, format)
  }
  return format
}

/** `x` según `spec`; con `signed`, un + delante de lo positivo. Lo que redondeado es cero no lleva
 *  signo. */
export function formatNumber(x: number, spec: NumberSpec, signed = false): string {
  const n = numberFormat({
    minimumFractionDigits: spec.decimals,
    maximumFractionDigits: spec.decimals,
    signDisplay: signed ? 'exceptZero' : 'negative',
  }).format(x * spec.scale)
  if (!spec.unit) return n
  return ATTACHED_UNITS.includes(spec.unit) ? `${n}${spec.unit}` : `${n}\u00a0${spec.unit}`
}

/** `x` con `decimals` fijos, truncado hacia abajo en vez de redondeado: lo que se lee nunca es
 *  más de lo que hay. Para una cifra que se enseña junto a un listón, como el DSR y su 0.95:
 *  redondeado, un 0.9496 se leería "0.950" sin llegar. Lo mismo que `judge.dsr_text`, que
 *  escribe la cifra en los mensajes de `freeze`. */
export function formatFloor(x: number, decimals: number): string {
  const rounded = Number(x.toFixed(decimals))
  // El redondeo subió: un paso atrás.
  const shown = rounded > x ? rounded - 10 ** -decimals : rounded
  return formatNumber(shown, { unit: '', scale: 1, decimals })
}

/** Una métrica con su formato: '5.90%', '+58.98 USDC', 'yes'. Lo que falta, '—'. */
export function formatMetric(value: unknown, m: MetricInfo): string {
  if (value === null || value === undefined) return '—'
  if (m.kind === 'bool') return value ? 'yes' : 'no'
  if (m.kind === 'date') return `${formatIso(String(value))} UTC`
  if (typeof value !== 'number' || m.decimals === null) return String(value)
  return formatNumber(value, { ...m, decimals: m.decimals }, m.signed)
}

/** Un valor sin formato conocido (parámetros, cuenta, métricas que el servidor no describe). */
export function formatValue(v: unknown): string {
  if (v === null || v === undefined) return '—'
  if (typeof v === 'boolean') return v ? 'yes' : 'no'
  if (typeof v === 'string') return ISO_TIME.test(v) ? formatIso(v) : v
  if (typeof v !== 'number') return JSON.stringify(v)
  if (Number.isInteger(v) || Math.abs(v) >= 1000)
    return formatNumber(v, { unit: '', scale: 1, decimals: Number.isInteger(v) ? 0 : 2 })
  return numberFormat({ maximumSignificantDigits: 4 }).format(v)
}

/** '2026-11-28T00:37:00Z' (ISO UTC) como '2026-11-28 00:37 UTC'. */
export function utcText(iso: string): string {
  return `${iso.slice(0, 10)} ${iso.slice(11, 16)} UTC`
}

/** Cuánto va de `from` a `to` (ISO), a grano grueso: '2 d 22 h ago', '3 h 5 min ago', '40 min
 *  ago'; nunca negativo. */
export function ago(from: string, to: string): string {
  const minutes = Math.max(0, Math.floor((Date.parse(to) - Date.parse(from)) / 60000))
  const [d, h, m] = [Math.floor(minutes / 1440), Math.floor(minutes / 60) % 24, minutes % 60]
  if (d) return `${d} d ${h} h ago`
  if (h) return `${h} h ${m} min ago`
  return `${m} min ago`
}

/** La moneda de los precios si la API no la dice (un servidor de antes, o un instrumento sin su
 *  definición en el catálogo, chart.NO_QUOTE): un nombre genérico, nunca "$". */
export const NO_QUOTE = 'quote'

/** `n` y `word`, en plural si no es 1: '1 drawing', '14 drawings', '0 bars'. */
export const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`
