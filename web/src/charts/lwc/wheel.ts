// La rueda del ratón sobre un gráfico: ampliar, reducir y desplazar el tiempo.

import type { IChartApi } from 'lightweight-charts'
import type { BarRange } from '../index'
import { panSteps, zoomAround, zoomSteps } from '../range'

/** Píxeles por unidad de `deltaMode` (píxel, línea, página). */
const WHEEL_UNIT = [1, 40, 800]
/** Píxeles de un paso de rueda en Chrome: valen un paso entero de range.ts. */
const WHEEL_STEP = 100

/** La rueda amplía o reduce dejando fija la última vela visible, como TradingView; hacia atrás,
 *  más allá del run, hasta unas 100 velas por píxel (minBarSpacing). Con Shift, o si el gesto es
 *  horizontal (panel táctil; Chrome en Linux da así Shift+rueda), desplaza. Con Alt amplía
 *  alrededor del cursor (vista libre: el precio lo amplía quien llama). Con Ctrl, como sin él (los
 *  enlazados los amplía quien llama), y no llega al navegador, que ampliaría la página. Los gestos
 *  finos mueven una fracción de paso; los bruscos, un paso como mucho. Parte
 *  de `pending`, el rango pedido que aún no se ve, si lo hay. Devuelve el rango que puso y cuánto
 *  cambió su ancho (1 si desplazó o ya no se podía ampliar ni reducir), o null si no movió nada. */
export function wheel(
  chart: IChartApi,
  e: WheelEvent,
  pending: BarRange | null,
): { range: BarRange; zoom: number } | null {
  // Siempre, también sin datos aún: si no, Ctrl+rueda ampliaría la página.
  e.preventDefault()
  const r = pending ?? chart.timeScale().getVisibleLogicalRange()
  if (!r) return null
  const horizontal = Math.abs(e.deltaX) > Math.abs(e.deltaY)
  const delta = (horizontal ? e.deltaX : e.deltaY) * WHEEL_UNIT[e.deltaMode]
  const steps = Math.max(-1, Math.min(1, delta / WHEEL_STEP))
  const pan = horizontal || e.shiftKey
  const x = e.clientX - chart.chartElement().getBoundingClientRect().left
  const pivot = e.altKey && !e.ctrlKey ? chart.timeScale().coordinateToLogical(x) : null
  // Más velas no caben ni a minBarSpacing: la librería no reduciría más.
  const maxBars = chart.timeScale().width() / chart.options().timeScale.minBarSpacing
  let range = zoomSteps(r, steps, maxBars)
  if (pan) range = panSteps(r, steps)
  else if (pivot !== null) range = zoomAround(r, pivot, steps, maxBars)
  chart.timeScale().setVisibleLogicalRange(range)
  return { range, zoom: (range.to - range.from) / (r.to - r.from) }
}
