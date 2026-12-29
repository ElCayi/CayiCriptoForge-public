// Las marcas del run sobre el precio (PriceChart.setMarks): una pastilla pequeña con un texto
// corto ("LIQ", "STOP") o, en el cierre por fin de datos, solo el texto ("end of data"), sobre la
// vela de la marca o debajo, fuera de ella y de su triángulo. Un "primitive" de la serie de velas,
// encima de todo menos el anillo.

import type {
  IChartApi,
  IPrimitivePaneRenderer,
  ISeriesApi,
  ISeriesPrimitive,
  SeriesType,
  Time,
} from 'lightweight-charts'
import { COLORS } from '../../theme'
import type { Candle, RunMark } from '../index'
import { toTime } from './base'
import { MAX_WIDTH } from './fillsize'

/** El tamaño de la letra, el relleno de la pastilla y su borde, en píxeles CSS: pequeña. */
const FONT = 10
const PAD_X = 3
const HEIGHT = 13
const BORDER = 1
/** Lo que se aparta de la punta del triángulo: su alto más grande (fillsize.ts), su borde y su
 *  contorno, y un poco de aire. Y nunca encima de la vela. */
const CLEAR = Math.round((MAX_WIDTH * 5) / 9) + 5
/** Lo que se aparta de la vela: de su máximo hacia arriba, o de su mínimo hacia abajo. */
const ABOVE = 6

/** Las marcas de `chart`, colgadas de su serie de velas: `set` las cambia y `candle` da la vela
 *  de cada apertura (su máximo, para una marca sin precio). */
export function runMarksPrimitive(
  chart: IChartApi,
  candle: (time: number) => Candle | undefined,
): ISeriesPrimitive<Time> & { set(marks: RunMark[]): void; drawn(): RunMark[] } {
  let marks: RunMark[] = []
  let series: ISeriesApi<SeriesType> | null = null
  let redraw: (() => void) | null = null
  let placed: { mark: RunMark; x: number; y: number; up: boolean }[] = []
  const renderer: IPrimitivePaneRenderer = {
    draw: (target) =>
      target.useBitmapCoordinateSpace(
        ({ context, bitmapSize, horizontalPixelRatio: h, verticalPixelRatio: v }) => {
          context.font = `600 ${Math.round(FONT * v)}px ui-monospace, monospace`
          context.textBaseline = 'middle'
          context.textAlign = 'center'
          for (const { mark, x, y, up } of placed) {
            const width = context.measureText(mark.text).width + 2 * PAD_X * h
            const height = HEIGHT * v
            // Centrada en su vela y con su borde de abajo en `y` (`up`) o el de arriba, pero
            // dentro del panel: la liquidación cae siempre en la última vela, junto al eje.
            const inside = (at: number, size: number, room: number) =>
              Math.round(Math.max(0, Math.min(at, room - size)))
            const left = inside(x * h - width / 2, width, bitmapSize.width)
            const top = inside(up ? y * v - height : y * v, height, bitmapSize.height)
            context.fillStyle = COLORS.background
            context.beginPath()
            context.roundRect(left, top, width, height, 2 * h)
            context.fill()
            if (mark.boxed) {
              context.strokeStyle = mark.color
              context.lineWidth = Math.max(1, Math.round(BORDER * h))
              context.stroke()
            }
            context.fillStyle = mark.color
            context.fillText(mark.text, left + width / 2, top + height / 2 + v / 2)
          }
        },
      ),
  }
  return {
    set: (next) => {
      marks = next
      redraw?.()
    },
    drawn: () => placed.map((p) => p.mark),
    attached: (param) => {
      series = param.series
      redraw = param.requestUpdate
    },
    detached: () => {
      series = null
      redraw = null
    },
    updateAllViews: () => {
      placed = []
      if (!series) return
      const scale = chart.timeScale()
      for (const mark of marks) {
        const x = scale.timeToCoordinate(toTime(mark.time))
        const c = candle(mark.time)
        if (x === null || !c) continue
        // Del lado de la vela más cercano a su punta (sin precio, encima), fuera de la vela y de
        // su triángulo: una venta cuelga sobre su punta, y una compra, debajo.
        const up = mark.price === null || mark.price >= (c.high + c.low) / 2
        const tip = mark.price === null ? null : series.priceToCoordinate(mark.price)
        const edge = series.priceToCoordinate(up ? c.high : c.low)
        if (edge === null) continue
        let y = up ? edge - ABOVE : edge + ABOVE
        if (tip !== null && up && mark.side === 'sell') y = Math.min(y, tip - CLEAR)
        if (tip !== null && !up && mark.side === 'buy') y = Math.max(y, tip + CLEAR)
        placed.push({ mark, x, y, up })
      }
    },
    paneViews: () => [{ renderer: () => renderer, zOrder: () => 'top' }],
  }
}
