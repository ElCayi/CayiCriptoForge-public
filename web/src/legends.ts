// Cómo se escribe una vela: en la leyenda de cada gráfico (HTML, con el formato de la interfaz),
// en sus ejes (chartFormat) y al copiarla (texto crudo, para una hoja o un programa).

import type { Candle, ValueFormat } from './charts'
import {
  formatNumber,
  formatSeconds,
  formatValue,
  isoUtc,
  type NumberSpec,
  weekday,
} from './format'
import { escapeHtml } from './help'
import { rising } from './indicators'
import { wordsOf } from './legendfit'
import { candles, densityNote, gapBefore, gapNote, shownTpo, shownVolume } from './legendnotes'
import { markText } from './marks'
import { valueNoteLabel } from './runinfo'
import {
  type CurveColumn,
  type Fill,
  PRICE,
  reconstructedNote,
  type Shown,
  sideOf,
  VOLUME,
  WEEK_DAYS,
} from './shown'
import { copiedLines } from './studies'
import { tpoNote } from './tpo'
import { volumeNote } from './vprofile'

/** Cuántos fills de una vela caben en la leyenda; del resto, solo cuántos son. */
const LEGEND_FILLS = 3

/** Lo que escribe un gráfico en su eje, su cruz y su última marca: el número, sin la unidad, que
 *  va en la leyenda (y así el eje no se ensancha y los gráficos apilados siguen alineados). */
export const chartFormat = (spec: NumberSpec): ValueFormat => ({
  format: (v) => formatNumber(v, { ...spec, unit: '' }),
  step: 10 ** -spec.decimals / spec.scale,
})

const compact = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 2 })

/** Lo que escribe el eje del volumen: compacto (3.16K, 20M), o sería más ancho que el de precios
 *  y los gráficos apilados dejarían de tener sus tiempos uno encima del otro. */
export const volumeAxisFormat: ValueFormat = {
  format: (v) => compact.format(v),
  step: 10 ** -VOLUME.decimals,
}

export function legend(): HTMLElement {
  const el = document.createElement('div')
  el.className = 'legend'
  return el
}

/** La línea de la vela: los nombres en gris y los valores en el color de su cuerpo. */
export function ohlcv(c: Candle): string {
  const dir = rising(c) ? 'up' : 'down'
  const price = (name: string, x: number) =>
    `<span class="muted">${name}</span> <span class="${dir}">${formatNumber(x, PRICE)}</span>`
  return `<span class="muted">${formatSeconds(c.time)}</span> ${price('O', c.open)}
    ${price('H', c.high)} ${price('L', c.low)} ${price('C', c.close)}
    <span class="muted">V</span> ${formatNumber(c.volume, VOLUME)}`
}

/** Las palabras de la línea de una vela de `view` con sus valores más anchos, para saber cuánto
 *  ocupa sin mirar la de debajo de la cruz (legendfit.ts). */
export function candleWords(view: Shown): number[] {
  let price = 0
  let volume = 0
  for (const c of view.candles) {
    price = Math.max(price, c.high)
    volume = Math.max(volume, c.volume)
  }
  const p = formatNumber(price, PRICE)
  return wordsOf(
    `${formatSeconds(view.candles[0]?.time ?? 0)} O ${p} H ${p} L ${p} C ${p} ` +
      `V ${formatNumber(volume, VOLUME)}`,
  )
}

/** Los valores de la curva bajo la cruz, en el orden de `curve`. */
export function curveValues(curve: CurveColumn[], values: (number | null)[]): string {
  return curve
    .map(({ title, format }, i) => {
      const v = values[i]
      return `${title} <b>${v === null ? '—' : formatNumber(v, format)}</b>`
    })
    .join(' · ')
}

const fillText = (f: Fill) =>
  `${f.side} ${formatValue(f.quantity)} @ ${formatNumber(f.price, PRICE)}`

/** Los fills de una vela, en una línea; vacío sin ninguno. */
export function fillsLegend(fills: Fill[] = []): string {
  if (!fills.length) return ''
  const listed = fills
    .slice(0, LEGEND_FILLS)
    .map((f) => `<span class="${sideOf(f.side)}">${escapeHtml(fillText(f))}</span>`)
  const more = fills.length - listed.length
  return `${listed.join(' · ')}${more ? ` <span class="muted">+${more} more</span>` : ''}`
}

/** Un aviso en su línea, en HTML, para la leyenda de la equity; vacío sin él. */
const noteLine = (note: string | null, className = 'gap') =>
  note ? `<br><span class="${className}">${escapeHtml(note)}</span>` : ''

/** El de densityNote, para la equity. */
export const densityLegend = (perPixel: number | null): string =>
  noteLine(densityNote(perPixel), 'muted')

/** El de gapNote, para la equity. */
export const gapLegend = (view: Shown | null, time: number | null): string =>
  noteLine(view && time !== null ? gapNote(view, time) : null)

/** El de una vela marcada como reconstruida (`reconstructedCandles`), para la equity. */
export const reconstructedLegend = (view: Shown | null, time: number | null): string =>
  noteLine(
    view && time !== null && view.reconstructed.has(time) ? reconstructedNote(view.tf) : null,
  )

/** El nombre de un motivo de parada del grid, de /api/help (STOP_REASONS). */
export const stopReason = (code: string) => valueNoteLabel('grid_stop_reason', code)

/** La vela `i` en texto, para pegarla en una hoja o leerla un programa (decisión de Cayi): números
 *  crudos con toda su precisión, sin separador de miles; los indicadores que se ven, por su nombre
 *  (vacío en el calentamiento); la curva, por nombre de columna (en sus unidades: liq_distance es
 *  una fracción) y al cierre de la vela (o lo peor de ella o, si es más fina, de la barra del run
 *  que la contiene), como en chart.py; tiempos en ISO 8601 UTC; un valor que falta, vacío. Todo
 *  sale de los datos de esa vela, no de lo que enseñan las cruces. Si la vela está marcada como
 *  reconstruida, si a la semana le faltan días, si su perfil TPO o el de volumen está incompleto (o
 *  no lo tiene, y por qué) o si falta un tramo de velas justo antes, lo dice al final. */
export function candleText(view: Shown, i: number): string {
  const c = view.candles[i]
  const lines = [
    `Run: ${view.runId}`,
    `Timeframe: ${view.tf}`,
    `Time: ${isoUtc(c.time * 1000)} (${weekday(c.time)}, candle open)`,
    `Open: ${c.open}`,
    `High: ${c.high}`,
    `Low: ${c.low}`,
    `Close: ${c.close}`,
    `Volume: ${c.volume}`,
    ...copiedLines(view.studies, i),
  ]
  for (const { column, worst } of view.curve) {
    lines.push(
      `${column} (${worst ? 'worst in candle or its run bar' : 'at close'}): ${view.series[column][i] ?? ''}`,
    )
  }
  for (const f of view.fills.get(c.time) ?? []) {
    lines.push(`Fill: ${f.side} ${f.quantity} @ ${f.price} at ${isoUtc(f.ts)}`)
  }
  for (const e of view.eventsAt.get(c.time) ?? []) {
    lines.push(`Mark: ${markText(e, stopReason)} at ${isoUtc(e.ts)}`)
  }
  if (view.reconstructed.has(c.time)) lines.push(`Data: ${reconstructedNote(view.tf)}`)
  const days = view.shortWeeks.get(c.time)
  if (days !== undefined) lines.push(`Days: ${days} of ${WEEK_DAYS}`)
  const partial = tpoNote(shownTpo(view), c.time)
  if (partial) lines.push(partial)
  const partialVolume = volumeNote(shownVolume(view), c.time)
  if (partialVolume) lines.push(partialVolume)
  const gap = gapBefore(view, c.time)
  if (gap) {
    const since = isoUtc(gap.since * 1000)
    lines.push(`Gap before: ${gap.missing} ${candles(gap.missing)} missing since ${since}`)
  }
  return lines.join('\n')
}
