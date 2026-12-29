// El eje de tiempo de un gráfico: de un instante a su posición de vela y al revés, con huecos y
// fuera de los datos. Con él se sincronizan gráficos de marcos distintos (sus posiciones no se
// corresponden) y se podrán anclar dibujos, guardados en tiempo y precio, nunca en posición. Puro:
// sin la librería ni el DOM.
//
// La vela i ocupa las posiciones [i - 0.5, i + 0.5): de su apertura, times[i], a su cierre,
// times[i] + step. Un hueco de datos no ocupa ancho (como en el gráfico): el cierre de la vela de
// antes y la apertura de la de después caen en la misma posición. Antes de la primera vela y tras
// la última se extrapola a paso fijo, porque la rueda deja alejarse más allá del run.

import type { BarRange } from './index'

/** Las aperturas de las velas de un gráfico (segundos UTC, en orden) y su marco en segundos. */
export interface TimeAxis {
  times: number[]
  step: number
}

/** Lo que la vista enseña más allá de `to`, en posiciones: un BarRange va del centro de la vela
 *  del borde izquierdo al de la del derecho (Lightweight Charts 5.2.1, indexToCoordinate). */
const EDGE = 0.5

/** El índice de la última vela que abre en `t` o antes; -1 si no hay ninguna. */
function lastAtOrBefore(times: number[], t: number): number {
  let lo = 0
  for (let hi = times.length; lo < hi; ) {
    const mid = (lo + hi) >> 1
    if (times[mid] <= t) lo = mid + 1
    else hi = mid
  }
  return lo - 1
}

/** La posición (fraccionaria) del instante `t`; null sin velas. Dentro de un hueco, la de su
 *  borde. */
export function positionOf({ times, step }: TimeAxis, t: number): number | null {
  if (!times.length) return null
  const i = Math.max(lastAtOrBefore(times, t), 0)
  const inGap = i < times.length - 1 && t >= times[i] + step
  return inGap ? i + 0.5 : i - 0.5 + (t - times[i]) / step
}

/** El instante en la posición `x`; null sin velas. */
export function timeAt({ times, step }: TimeAxis, x: number): number | null {
  if (!times.length) return null
  const i = Math.min(Math.max(Math.round(x), 0), times.length - 1)
  return times[i] + (x - i + 0.5) * step
}

/** El índice de la vela que contiene el instante `t` (de su apertura a su cierre, sin este), o
 *  null si cae en un hueco o fuera de los datos. Por debajo, no la siguiente: Lightweight Charts
 *  pone la cruz en la vela siguiente a un instante que no es de una vela. */
export function containing({ times, step }: TimeAxis, t: number): number | null {
  const i = lastAtOrBefore(times, t)
  return i >= 0 && t < times[i] + step ? i : null
}

/** El instante del borde derecho de la vista `range`; null sin velas. */
export const edgeTime = (axis: TimeAxis, range: BarRange) => timeAt(axis, range.to + EDGE)

/** El instante del borde izquierdo de la vista `range`; null sin velas. */
export const startTime = (axis: TimeAxis, range: BarRange) => timeAt(axis, range.from - EDGE)

/** La vista que va del instante `from` al `to`, de borde a borde; null sin velas. */
export function between(axis: TimeAxis, from: number, to: number): BarRange | null {
  const left = positionOf(axis, from)
  const right = positionOf(axis, to)
  return left === null || right === null ? null : { from: left + EDGE, to: right - EDGE }
}

/** La vista de `width` posiciones (como BarRange: to - from) con el borde derecho en el instante
 *  `t`; null sin velas. */
export function endingAt(axis: TimeAxis, t: number, width: number): BarRange | null {
  const x = positionOf(axis, t)
  return x === null ? null : { from: x - EDGE - width, to: x - EDGE }
}

/** Lo más adelante que llega el instante del borde derecho de una vista de `width` posiciones
 *  (como BarRange: to - from); null con menos de dos velas. Lightweight Charts deja a la vista al
 *  menos dos velas: `from` no pasa de la penúltima (5.2.1, TimeScale._correctOffset). */
export function farthestEdge(axis: TimeAxis, width: number): number | null {
  const n = axis.times.length
  return n < 2 ? null : edgeTime(axis, { from: n - 2, to: n - 2 + width })
}
