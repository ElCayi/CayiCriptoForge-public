// Lo que la librería de dibujos no pinta de una caja largo/corto (barra-diseno.md §2): su
// liquidación (una raya hasta el eje de precios), el caso rojo (el stop más allá de la
// liquidación: borde rojo y lo de más allá rayado) y, si la liquidación queda fuera de la vista,
// un aviso en el borde del gráfico ("▼ Liq. 88,744 (−8.80%)"). Un primitive de la serie de las
// velas; los números, del servidor (drawing/position.ts).

import type {
  IChartApi,
  IPrimitivePaneRenderer,
  ISeriesApi,
  ISeriesPrimitive,
  SeriesType,
  Time,
} from 'lightweight-charts'
import { COLORS } from '../../theme'
import type { BoxOverlay } from '..'
import { toTime } from './base'

/** Una caja ya puesta en píxeles. */
interface Placed {
  box: BoxOverlay
  x0: number
  x1: number
  yEntry: number
  yStop: number
  yLiq: number | null
}

/** La liquidación de `p`, una raya de la caja hasta el eje de precios, con su precio. */
function drawLiquidation(c: CanvasRenderingContext2D, p: Placed, yLiq: number, width: number) {
  const left = Math.min(p.x0, p.x1)
  c.strokeStyle = COLORS.down
  c.lineWidth = 1
  c.setLineDash([4, 3])
  c.beginPath()
  c.moveTo(left, yLiq)
  c.lineTo(width, yLiq)
  c.stroke()
  c.setLineDash([])
  c.fillStyle = COLORS.down
  c.font = '11px sans-serif'
  c.fillText(`Liq. ${p.box.liqText}`, left + 4, yLiq - 3)
}

/** El caso rojo de `p` (el stop más allá de la liquidación): borde rojo de la entrada al stop y,
 *  rayado, lo que queda más allá de la liquidación. */
function drawBeyond(c: CanvasRenderingContext2D, p: Placed) {
  const left = Math.min(p.x0, p.x1)
  const right = Math.max(p.x0, p.x1)
  const top = Math.min(p.yEntry, p.yStop)
  const bottom = Math.max(p.yEntry, p.yStop)
  c.strokeStyle = COLORS.down
  c.lineWidth = 2
  c.strokeRect(left, top, right - left, bottom - top)
  if (p.yLiq === null) return
  const y0 = Math.max(top, Math.min(p.yLiq, p.yStop))
  const y1 = Math.min(bottom, Math.max(p.yLiq, p.yStop))
  c.save()
  c.beginPath()
  c.rect(left, y0, right - left, y1 - y0)
  c.clip()
  c.lineWidth = 1
  for (let x = left - (y1 - y0); x < right; x += 6) {
    c.beginPath()
    c.moveTo(x, y1)
    c.lineTo(x + (y1 - y0), y0)
    c.stroke()
  }
  c.restore()
}

/** El aviso de `p` con la liquidación fuera de la vista, en el borde de arriba o de abajo; da su
 *  texto. */
function drawEdgeNotice(c: CanvasRenderingContext2D, p: Placed, height: number): string {
  // Sin coordenada, por el lado: la liquidación de un largo queda debajo.
  const below = p.yLiq === null ? p.box.side === 'long' : p.yLiq > height
  const text = `${below ? '▼' : '▲'} Liq. ${p.box.liqText} (${p.box.liqPercentText})`
  const left = Math.min(p.x0, p.x1)
  const y = below ? height - 6 : 14
  c.font = '12px sans-serif'
  const w = c.measureText(text).width + 8
  c.fillStyle = COLORS.panel
  c.fillRect(left, y - 12, w, 16)
  c.fillStyle = COLORS.down
  c.fillText(text, left + 4, y)
  return text
}

/** Crea el primitive; `boxes()` da las cajas de ahora. */
export function positionOverlays(
  chart: IChartApi,
  series: ISeriesApi<SeriesType>,
  boxes: () => BoxOverlay[],
): ISeriesPrimitive<Time> & { redraw(): void; edges(): string[] } {
  let placed: Placed[] = []
  let edgeTexts: string[] = []
  let request: (() => void) | null = null
  const renderer: IPrimitivePaneRenderer = {
    draw: (target) =>
      target.useMediaCoordinateSpace(({ context: c, mediaSize }) => {
        edgeTexts = []
        for (const p of placed) {
          const y = p.yLiq
          const inView = y !== null && y >= 0 && y <= mediaSize.height
          if (inView) drawLiquidation(c, p, y, mediaSize.width)
          if (p.box.beyond) drawBeyond(c, p)
          if (!inView) edgeTexts.push(drawEdgeNotice(c, p, mediaSize.height))
        }
      }),
  }
  return {
    attached: ({ requestUpdate }) => {
      request = requestUpdate
    },
    detached: () => {
      request = null
    },
    updateAllViews: () => {
      const scale = chart.timeScale()
      placed = []
      for (const box of boxes()) {
        const x0 = scale.timeToCoordinate(toTime(box.from))
        const x1 = scale.timeToCoordinate(toTime(box.to))
        const yEntry = series.priceToCoordinate(box.entry)
        const yStop = series.priceToCoordinate(box.stop)
        if (x0 === null || yEntry === null || yStop === null) continue
        placed.push({
          box,
          x0,
          x1: x1 ?? x0 + 80,
          yEntry,
          yStop,
          yLiq: box.liquidation > 0 ? series.priceToCoordinate(box.liquidation) : null,
        })
      }
    },
    paneViews: () => [{ renderer: () => renderer, zOrder: () => 'top' as const }],
    redraw: () => request?.(),
    edges: () => edgeTexts,
  }
}
