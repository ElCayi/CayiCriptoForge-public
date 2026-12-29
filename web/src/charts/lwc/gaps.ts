// Las rayas verticales de todo el alto de un panel: las de los huecos de datos, la de la parada
// de un grid y, en los paneles de debajo de las velas, las líneas verticales de los dibujos. Un
// "primitive" (plugin de dibujo) de una serie.

import type {
  IChartApi,
  IPrimitivePaneRenderer,
  ISeriesApi,
  ISeriesPrimitive,
  Logical,
  SeriesType,
  Time,
} from 'lightweight-charts'
import { COLORS } from '../../theme'
import type { DrawnVertical } from '..'
import { toTime } from './base'

/** Cómo es una raya: su color, si es discontinua y si va en el borde de su vela con la anterior
 *  (los huecos: la raya separa lo que falta) o por su centro (la parada: la raya es esa vela). */
interface Style {
  color: string
  dashed: boolean
  at: 'edge' | 'center'
}

/** Los huecos: gris claro y discontinua, entre las velas de los dos lados. */
const GAP: Style = { color: COLORS.gap, dashed: true, at: 'edge' }
/** La parada de un grid (Mk-1-b): sólida y en su color, por el centro de su vela, para que no se
 *  confunda con un hueco. */
const STOP: Style = { color: COLORS.markStop, dashed: false, at: 'center' }

/** Las rayas de los huecos de datos (TimeChart.setGaps), de un panel: se cuelga de una de sus
 *  series y ocupa su alto. `times()`, la primera vela tras cada hueco. Mientras está puesta, su
 *  forma de pedir que se redibuje está en `redraws`. */
export const gapLines = (chart: IChartApi, times: () => number[], redraws: Set<() => void>) =>
  verticalLines(chart, times, redraws, GAP)

/** La raya de la parada de un grid (TimeChart.setStops), de un panel, como gapLines: `times()`, la
 *  vela de cada parada. */
export const stopLines = (chart: IChartApi, times: () => number[], redraws: Set<() => void>) =>
  verticalLines(chart, times, redraws, STOP)

function verticalLines(
  chart: IChartApi,
  times: () => number[],
  redraws: Set<() => void>,
  style: Style,
): ISeriesPrimitive<Time> {
  let xs: number[] = []
  let redraw: (() => void) | null = null
  const renderer: IPrimitivePaneRenderer = {
    draw: (target) =>
      target.useBitmapCoordinateSpace(({ context, bitmapSize, horizontalPixelRatio: ratio }) => {
        context.strokeStyle = style.color
        context.lineWidth = Math.max(1, Math.floor(ratio))
        context.setLineDash(style.dashed ? [4 * ratio, 4 * ratio] : [])
        context.beginPath()
        for (const x of xs) {
          // Media raya a cada lado del píxel: con ancho 1 queda nítida, sin repartirse en dos.
          const px = Math.round(x * ratio) + context.lineWidth / 2
          context.moveTo(px, 0)
          context.lineTo(px, bitmapSize.height)
        }
        context.stroke()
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
      const scale = chart.timeScale()
      xs = []
      // La librería solo da el sitio de posiciones enteras.
      const at = (position: number) => scale.logicalToCoordinate(position as Logical)
      for (const time of times()) {
        const i = scale.timeToIndex(toTime(time))
        if (i === null) continue
        if (style.at === 'center') {
          const x = at(i)
          if (x !== null) xs.push(x)
          continue
        }
        // Entre la vela y la anterior.
        const [before, after] = [at(i - 1), at(i)]
        if (before !== null && after !== null) xs.push((before + after) / 2)
      }
    },
    paneViews: () => [{ renderer: () => renderer }],
  }
}

/** Las líneas verticales de los dibujos en un panel de debajo de las velas (Volume, %B, Equity…):
 *  en el de las velas las pinta la librería de dibujos, y aquí siguen por los demás, como en
 *  TradingView. `lines()`, cada una en la vela que la contiene (ya resuelta), por su centro. */
export function drawnLines(
  chart: IChartApi,
  series: ISeriesApi<SeriesType>,
  lines: () => DrawnVertical[],
  redraws: Set<() => void>,
  placedIn: (pane: number, count: number) => void,
): ISeriesPrimitive<Time> {
  let placed: (DrawnVertical & { x: number })[] = []
  let redraw: (() => void) | null = null
  const renderer: IPrimitivePaneRenderer = {
    draw: (target) =>
      target.useBitmapCoordinateSpace(({ context, bitmapSize, horizontalPixelRatio: ratio }) => {
        for (const l of placed) {
          context.strokeStyle = l.color
          context.lineWidth = Math.max(1, Math.round(l.width * ratio))
          context.setLineDash(l.dashed ? [6 * ratio, 4 * ratio] : [])
          const px = Math.round(l.x * ratio) + (context.lineWidth % 2) / 2
          context.beginPath()
          context.moveTo(px, 0)
          context.lineTo(px, bitmapSize.height)
          context.stroke()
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
      placed = []
      const pane = series.getPane().paneIndex()
      // En el de las velas, la librería de dibujos.
      if (pane === 0) return
      const scale = chart.timeScale()
      for (const l of lines()) {
        const x = scale.timeToCoordinate(toTime(l.time))
        if (x !== null) placed.push({ ...l, x })
      }
      placedIn(pane, placed.length)
    },
    paneViews: () => [{ renderer: () => renderer }],
  }
}
