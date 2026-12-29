// Los fills sobre el precio: un "primitive" (plugin de dibujo) de la serie de velas que pinta un
// triángulo pequeño con la punta en el precio del fill. Su tamaño, en fillsize.ts.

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
import type { Marker } from '../index'
import { borderOf, commonSize, fillSize, halfOf, MAX_WIDTH, rowsOf, shows } from './fillsize'

/** Un fill en la posición de su vela en el eje de tiempo, con su contorno si lo lleva. */
export interface PlacedFill {
  index: number
  price: number
  side: Marker['side']
  outline?: string
}

/** El grosor del contorno de color (el de la liquidación), en píxeles CSS. */
const RING = 2

/** Un contorno de color alrededor del triángulo: su color y su ancho, en píxeles del dispositivo. */
interface Ring {
  color: string
  width: number
}

/** Un triángulo ya pintado en un lienzo pequeño, para copiarlo entero en cada fill: `outline`, la
 *  silueta del borde (color del fondo); `fill`, el triángulo de su color, con transparencia
 *  alrededor. La punta queda en (`tipX`, `tipY`) del lienzo. */
interface Sprite {
  outline: HTMLCanvasElement
  fill: HTMLCanvasElement
  tipX: number
  tipY: number
}

/** Pinta los dos lienzos de un triángulo en píxeles del dispositivo: `half` columnas a cada lado
 *  de la punta en la base, `rows` filas y `border` píxeles de borde. Fila a fila y sin suavizado,
 *  para que la punta quede en una fila exacta. `down`: la base debajo de la punta (una compra). Con
 *  `ring`, un contorno de ese color de `ring.width` píxeles entre el triángulo y su borde. */
function paintSprite(
  half: number,
  rows: number,
  border: number,
  down: boolean,
  color: string,
  ring?: Ring,
): Sprite {
  const outer = border + (ring?.width ?? 0)
  const width = 2 * (half + outer) + 1
  const height = rows + 2 * outer
  const tipX = half + outer
  const tipY = down ? outer : height - 1 - outer
  const step = down ? 1 : -1
  const layer = (
    paint: string,
    extra: number,
    from: number,
    to: number,
    onto?: HTMLCanvasElement,
  ) => {
    const canvas = onto ?? document.createElement('canvas')
    if (!onto) {
      canvas.width = width
      canvas.height = height
    }
    const context = canvas.getContext('2d') as CanvasRenderingContext2D
    context.fillStyle = paint
    // La fila i desde la punta, `extra` píxeles más ancha por cada lado. Las del borde que
    // quedan antes de la punta o después de la base miden como la punta o como la base.
    for (let i = from; i < to; i++) {
      const w = Math.round((Math.min(Math.max(i, 0), rows - 1) * half) / (rows - 1)) + extra
      context.fillRect(tipX - w, tipY + step * i, 2 * w + 1, 1)
    }
    return canvas
  }
  const outline = layer(COLORS.background, outer, -outer, rows + outer)
  if (ring) layer(ring.color, ring.width, -ring.width, rows + ring.width, outline)
  return { outline, fill: layer(color, 0, 0, rows), tipX, tipY }
}

/** Los triángulos de los fills (PriceChart.setData), en el panel de la serie a la que se cuelga.
 *  Compra: blanca, apunta hacia arriba desde debajo del precio; venta: amarilla, hacia abajo desde
 *  encima. Todos los que se ven, del mismo tamaño: el que dan el ancho de las velas y el hueco de
 *  la vela más apretada (fillsize.ts); con muchos fills por píxel se solapan en vez de crecer.
 *  `setFills` los cambia, ordenados por vela: los visibles se buscan por bisección. */
export function fillMarks(
  chart: IChartApi,
): ISeriesPrimitive<Time> & { setFills(fills: PlacedFill[]): void } {
  let fills: PlacedFill[] = []
  let series: ISeriesApi<SeriesType> | null = null
  let redraw: (() => void) | null = null
  let marks: { index: number; x: number; y: number; side: Marker['side']; outline?: string }[] = []
  let barSpacing = 0
  // Los lienzos de los triángulos, por tamaño y lado; con pocos tamaños posibles, no crece mucho.
  const sprites = new Map<string, Sprite>()
  const sprite = (
    half: number,
    rows: number,
    border: number,
    side: Marker['side'],
    ring?: Ring,
  ) => {
    const key = `${half} ${rows} ${border} ${side} ${ring?.color ?? ''} ${ring?.width ?? 0}`
    let found = sprites.get(key)
    if (!found) {
      const buy = side === 'buy'
      found = paintSprite(half, rows, border, buy, buy ? COLORS.buy : COLORS.sell, ring)
      sprites.set(key, found)
    }
    return found
  }
  const renderer: IPrimitivePaneRenderer = {
    draw: (target) =>
      target.useBitmapCoordinateSpace(
        ({ context, bitmapSize, horizontalPixelRatio, verticalPixelRatio }) => {
          // La punta, en la fila del precio: la misma en que la librería pone sus líneas de precio
          // (los niveles del grid). Cuentan los que asoman de verdad, con su borde (`shows`), con
          // el tamaño que dan las velas sin mirar los fills: ninguno puede ser mayor.
          const border = borderOf(horizontalPixelRatio)
          const free = fillSize(barSpacing, Infinity, verticalPixelRatio)
          const shown = marks
            .map((m) => ({
              ...m,
              cx: Math.round(m.x * horizontalPixelRatio),
              tip: Math.round(m.y * verticalPixelRatio),
            }))
            .filter((m) => shows(m, free, bitmapSize, horizontalPixelRatio, verticalPixelRatio))
          // Todos, del tamaño que cabe en el sitio más apretado, medido entre las
          // filas en que se pintan y no entre los precios exactos.
          const size = commonSize(
            barSpacing,
            shown.map((m) => ({ ...m, y: m.tip })),
            verticalPixelRatio,
          )
          const half = halfOf(size.width, horizontalPixelRatio)
          const rows = rowsOf(size.height, verticalPixelRatio)
          const ringWidth = Math.max(1, Math.round(RING * horizontalPixelRatio))
          const spriteOf = (side: Marker['side'], outline?: string) =>
            sprite(
              half,
              rows,
              border,
              side,
              outline ? { color: outline, width: ringWidth } : undefined,
            )
          // Los fills que caen en el mismo píxel se pintan una sola vez; uno con contorno, aparte.
          const placed: { x: number; y: number; sprite: Sprite }[] = []
          const seen = new Set<string>()
          for (const { cx, tip, side, outline } of shown) {
            const key = `${cx} ${tip} ${side} ${outline ?? ''}`
            if (seen.has(key)) continue
            seen.add(key)
            const s = spriteOf(side, outline)
            placed.push({ x: cx - s.tipX, y: tip - s.tipY, sprite: s })
          }
          // Primero todos los bordes (oscuros: separan el triángulo de una vela) y luego los
          // triángulos: una compra y una venta al mismo precio forman un reloj de arena limpio.
          context.imageSmoothingEnabled = false
          for (const p of placed) context.drawImage(p.sprite.outline, p.x, p.y)
          for (const p of placed) context.drawImage(p.sprite.fill, p.x, p.y)
        },
      ),
  }
  return {
    setFills: (placed) => {
      fills = placed
      redraw?.()
    },
    attached: (param) => {
      series = param.series
      redraw = param.requestUpdate
    },
    detached: () => {
      series = null
      redraw = null
    },
    updateAllViews: () => {
      marks = []
      const scale = chart.timeScale()
      const range = scale.getVisibleLogicalRange()
      const x0 = scale.logicalToCoordinate(0 as Logical)
      const x1 = scale.logicalToCoordinate(1 as Logical)
      if (!series || !range || x0 === null || x1 === null) return
      barSpacing = x1 - x0
      // Los de las velas visibles y los que asoman por un borde, medio triángulo (el mayor) más
      // allá.
      const pad = 1 + (MAX_WIDTH / 2 + 1) / barSpacing
      for (let i = firstAt(fills, range.from - pad); i < fills.length; i++) {
        const { index, price, side, outline } = fills[i]
        if (index > range.to + pad) break
        const x = scale.logicalToCoordinate(index as Logical)
        const y = series.priceToCoordinate(price)
        if (x !== null && y !== null) marks.push({ index, x, y, side, outline })
      }
    },
    paneViews: () => [{ renderer: () => renderer }],
  }
}

/** Busca, por bisección en `fills` ordenados por vela, el primero cuya vela no queda antes de
 *  `index` (`fills.length` si no hay ninguno). */
function firstAt(fills: PlacedFill[], index: number): number {
  let lo = 0
  for (let hi = fills.length; lo < hi; ) {
    const mid = (lo + hi) >> 1
    if (fills[mid].index < index) lo = mid + 1
    else hi = mid
  }
  return lo
}
