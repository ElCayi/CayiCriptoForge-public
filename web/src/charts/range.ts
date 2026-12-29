// Cómo se mueve un rango visible (en posiciones de vela), igual con la rueda que con el teclado, y
// a qué tramo amplía Ctrl+arrastrar.

import type { BarRange } from './index'

/** Lo más que se amplía: velas a la vista. */
const MIN_BARS = 5
/** Cuánto amplía o reduce cada paso de rueda o de flecha: lo que TradingView, Bybit y Lightweight Charts
 *  sola (Cayi, 2026-12-29: "más brusco/rápido que los gráficos estandar"; hasta entonces, 1,15). */
export const ZOOM_STEP = 1.1
/** Cuánto desplaza cada paso, en fracción del ancho visible. */
const PAN_STEP = 0.1

const width = (r: BarRange) => r.to - r.from

/** Lo que cambia el ancho visible con `steps` pasos de zoom: menos de 1 amplía. */
export const zoomFactor = (steps: number) => ZOOM_STEP ** steps

/** Velas a la vista tras `steps` pasos de zoom, entre MIN_BARS y `maxBars`. */
const zoomedWidth = (r: BarRange, steps: number, maxBars: number) =>
  Math.min(Math.max(width(r) * zoomFactor(steps), MIN_BARS), maxBars)

/** Amplía (`steps` < 0) o reduce (> 0) dejando fija la última vela visible, como TradingView.
 *  Los gestos finos de un panel táctil dan fracciones de paso. `maxBars`, lo más que se reduce
 *  (el gráfico tampoco enseña más). */
export function zoomSteps(r: BarRange, steps: number, maxBars = Infinity): BarRange {
  const bars = zoomedWidth(r, steps, maxBars)
  return { from: r.to - bars, to: r.to }
}

/** Amplía o reduce como zoomSteps, pero dejando quieta la posición `pivot` (la del cursor). */
export function zoomAround(
  r: BarRange,
  pivot: number,
  steps: number,
  maxBars = Infinity,
): BarRange {
  const k = zoomedWidth(r, steps, maxBars) / width(r)
  return { from: pivot - (pivot - r.from) * k, to: pivot + (r.to - pivot) * k }
}

/** El tramo de posiciones de vela (fraccionarias, de borde a borde) entre los píxeles `a` y `b`
 *  del área de las velas, en cualquier orden. Lo que caiga fuera de ella (de 0 a `width`), sobre el
 *  eje de precios o fuera del gráfico, se recorta a su borde. `x0` y `spacing`, el píxel del centro
 *  de la vela 0 y lo que mide una vela (barPixels, lwc/band.ts). */
export function pixelSpan(
  a: number,
  b: number,
  width: number,
  x0: number,
  spacing: number,
): BarRange {
  const [left, right] = [a, b].map((x) => Math.min(Math.max(x, 0), width)).sort((p, q) => p - q)
  return { from: (left - x0) / spacing, to: (right - x0) / spacing }
}

/** La vista que enseña de lado a lado el tramo `span` (de borde a borde): del centro de su primera
 *  vela al de la última, media vela hacia dentro de cada borde. Uno de menos de MIN_BARS se amplía
 *  a MIN_BARS alrededor de su centro: no se amplía más que con la rueda. */
export function spanView(span: BarRange): BarRange {
  const view = { from: span.from + 0.5, to: span.to - 0.5 }
  if (width(view) >= MIN_BARS) return view
  const center = (span.from + span.to) / 2
  return { from: center - MIN_BARS / 2, to: center + MIN_BARS / 2 }
}

/** Desplaza `steps` pasos de un 10% del ancho visible: hacia el final del run si es positivo. */
export function panSteps(r: BarRange, steps: number): BarRange {
  return panBars(r, steps * PAN_STEP * width(r))
}

/** Desplaza `bars` velas: hacia el final del run si es positivo. */
export function panBars(r: BarRange, bars: number): BarRange {
  return { from: r.from + bars, to: r.to + bars }
}

/** El mismo ancho, empezando en la posición `from`. */
export function startAt(r: BarRange, from: number): BarRange {
  return { from, to: from + width(r) }
}

/** El mismo ancho, acabando en la posición `to`. */
export function endAt(r: BarRange, to: number): BarRange {
  return { from: to - width(r), to }
}
