// Los anillos de las velas de una fila del panel de trades: un "primitive" (plugin de dibujo) de la
// serie de velas que rodea cada vela elegida, de su mínimo a su máximo, con un rectángulo de
// esquinas redondeadas por encima de todo (velas, fills, indicadores).

import type {
  IChartApi,
  IPrimitivePaneRenderer,
  ISeriesApi,
  ISeriesPrimitive,
  SeriesType,
  Time,
} from 'lightweight-charts'
import { COLORS } from '../../theme'
import type { Candle } from '../index'
import { toTime } from './base'

/** Lo que el anillo deja entre él y la vela, por cada lado, y lo menos que mide de ancho y de
 *  alto, en píxeles CSS: con la vela de un píxel (muy alejada), el anillo sigue viéndose. */
const PAD = 4
const MIN_WIDTH = 12
const MIN_HEIGHT = 12
/** Su grosor y el radio de sus esquinas, en píxeles CSS. */
const LINE = 2
const RADIUS = 4

/** Los anillos de `chart`, colgados de `series`: `set` pone las velas a rodear (por su apertura) y
 *  `candle` da la de cada apertura (su mínimo y su máximo). `times` dice cuáles tiene ahora. */
export function ringMarks(
  chart: IChartApi,
  candle: (time: number) => Candle | undefined,
): ISeriesPrimitive<Time> & { set(times: number[]): void; times(): number[] } {
  let times: number[] = []
  let series: ISeriesApi<SeriesType> | null = null
  let redraw: (() => void) | null = null
  let boxes: { x: number; top: number; bottom: number; half: number }[] = []
  const renderer: IPrimitivePaneRenderer = {
    draw: (target) =>
      target.useBitmapCoordinateSpace(
        ({ context, horizontalPixelRatio: h, verticalPixelRatio: v }) => {
          context.strokeStyle = COLORS.ring
          context.lineWidth = Math.max(1, Math.round(LINE * h))
          for (const b of boxes) {
            const left = Math.round((b.x - b.half) * h)
            const right = Math.round((b.x + b.half) * h)
            const top = Math.round(b.top * v)
            const bottom = Math.round(b.bottom * v)
            context.beginPath()
            context.roundRect(left, top, right - left, bottom - top, RADIUS * h)
            context.stroke()
          }
        },
      ),
  }
  return {
    set: (next) => {
      times = next
      redraw?.()
    },
    times: () => times,
    attached: (param) => {
      series = param.series
      redraw = param.requestUpdate
    },
    detached: () => {
      series = null
      redraw = null
    },
    updateAllViews: () => {
      boxes = []
      if (!series) return
      const scale = chart.timeScale()
      const spacing = scale.options().barSpacing
      const half = Math.max(spacing / 2 + PAD, MIN_WIDTH / 2)
      for (const time of times) {
        const c = candle(time)
        const x = scale.timeToCoordinate(toTime(time))
        const high = c && series.priceToCoordinate(c.high)
        const low = c && series.priceToCoordinate(c.low)
        if (!c || x === null || high == null || low == null) continue
        const middle = (high + low) / 2
        const tall = Math.max(low - high + 2 * PAD, MIN_HEIGHT) / 2
        boxes.push({ x, top: middle - tall, bottom: middle + tall, half })
      }
    },
    paneViews: () => [{ renderer: () => renderer, zOrder: () => 'top' }],
  }
}
