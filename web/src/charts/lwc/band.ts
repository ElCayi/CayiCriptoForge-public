// Franjas tenues detrás de las velas: un "primitive" (plugin de dibujo) de una serie que sombrea
// tramos de posiciones de vela. Son la franja de la cruz, lo que ocupa en este gráfico la vela bajo
// la cruz de otro de marco mayor (TimeChart.setBand), las de las velas reconstruidas
// (TimeChart.setReconstructed) y el tramo de Ctrl+arrastrar (timechart.ts).

import type {
  IChartApi,
  IPrimitivePaneRenderer,
  ISeriesPrimitive,
  Logical,
  Time,
} from 'lightweight-charts'
import type { BarRange } from '../index'

/** Las franjas de color `color` entre las posiciones (fraccionarias) de cada tramo que dé
 *  `ranges()`, de un panel: se cuelga de una de sus series y ocupa su alto. Mientras está puesta,
 *  su forma de pedir que se redibuje está en `redraws`. */
export function bands(
  chart: IChartApi,
  ranges: () => BarRange[],
  color: string,
  redraws: Set<() => void>,
): ISeriesPrimitive<Time> {
  let spans: [number, number][] = []
  let redraw: (() => void) | null = null
  const renderer: IPrimitivePaneRenderer = {
    draw: (target) =>
      target.useBitmapCoordinateSpace(({ context, bitmapSize, horizontalPixelRatio: ratio }) => {
        context.fillStyle = color
        for (const [from, to] of spans) {
          const left = Math.round(from * ratio)
          // Al menos un píxel: una vela gruesa muy alejada sigue marcando dónde cae.
          const width = Math.max(Math.round(to * ratio) - left, 1)
          context.fillRect(left, 0, width, bitmapSize.height)
        }
      }),
  }
  return {
    attached: ({ requestUpdate }) => {
      redraw = requestUpdate
      redraws.add(requestUpdate)
    },
    detached: () => {
      if (redraw) redraws.delete(redraw)
    },
    updateAllViews: () => {
      const at = barPixels(chart)
      spans =
        at === null
          ? []
          : ranges().map((r) => [at.x0 + r.from * at.spacing, at.x0 + r.to * at.spacing])
    },
    paneViews: () => [{ renderer: () => renderer, zOrder: () => 'bottom' }],
  }
}

/** Dónde caen las posiciones de vela en el área de las velas: el píxel del centro de la vela 0 y
 *  lo que mide una vela, o null sin velas. La librería solo da el sitio de las posiciones enteras:
 *  las fraccionarias van en proporción. */
export function barPixels(chart: IChartApi): { x0: number; spacing: number } | null {
  const scale = chart.timeScale()
  const x0 = scale.logicalToCoordinate(0 as Logical)
  const x1 = scale.logicalToCoordinate(1 as Logical)
  return x0 === null || x1 === null ? null : { x0, spacing: x1 - x0 }
}
