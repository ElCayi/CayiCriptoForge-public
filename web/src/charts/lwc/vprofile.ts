// El perfil de volumen ≈ sobre el precio: un "primitive" de la serie de las velas, debajo de ellas
// (y encima del TPO), con su escala, también en log. Pinta lo que calcula el servidor
// (panel/volprofile.py), sin contar nada: una barra azul por fila, del largo de su volumen, más
// clara dentro de la Value Area; la fila del POC en magenta, y sus POC prolongados, también en
// magenta (docs/panel.md, "Perfil de volumen"). Solo los perfiles a la vista, y en cada píxel de
// alto, la más larga de sus filas (`pixelRows`, como los bloques del TPO). Con el TPO a la vez, un
// hueco antes del borde derecho de cada periodo y una línea de periodo (VpA). Lo que comparte con
// la primitiva del TPO (los rectángulos por color, la banda discontinua, los POC prolongados y el
// aviso de las filas), en profilepaint.ts.

import type { IChartApi, ISeriesApi, ISeriesPrimitive, Time } from 'lightweight-charts'
import { COLORS } from '../../theme'
import type { VolumeProfileDrawing, VolumeProfileShape } from '../index'
import { positionOf, type TimeAxis } from '../timeaxis'
import {
  BESIDE_SHARE,
  barSpan,
  detailOf,
  PERIOD_LINE,
  periodBreak,
  pixelRows,
  rowsInView,
  volumeEnd,
  WIDTH_SHARE,
} from '../tpo'
import { barPixels } from './band'
import {
  addPocLines,
  addRect,
  bitmapRenderer,
  fillDashed,
  fillRects,
  type PaneGeometry,
  pixelPricesOf,
  type Rects,
  rowsReporter,
} from './profilepaint'

/** Lo menos que mide de alto la fila del POC, en px CSS: con filas finas y lejos, no se vería. */
const MIN_POC = 2
/** Los colores de las barras, en el orden en que se pintan: el POC, encima. */
const LAYERS = [COLORS.vprofileOut, COLORS.vprofileVa, COLORS.vprofilePoc]

export interface VolumePrimitive extends ISeriesPrimitive<Time> {
  set(drawing: VolumeProfileDrawing | null): void
  onRows(cb: (rows: number[]) => void): void
  state(): {
    profiles: number
    drawn: number
    rows: number[]
    pocs: number
    side: string
    last: [number, number] | null
    /** Las líneas de periodo pintadas (VpA): su x, en px CSS (el borde del periodo), y su
     *  instante, en s UTC (donde empieza el perfil del TPO de su derecha). */
    lines: number[]
    lineTimes: number[]
    width: number
    paintMs: number
  }
}

/** El perfil de volumen de `series` (las velas de `chart`), en el eje de velas que dé `axis`;
 *  `tpoStarts`, dónde empiezan los perfiles del TPO pintado (s UTC), para el hueco y la línea de
 *  periodo (VpA). */
export function volumePrimitive(
  chart: IChartApi,
  series: ISeriesApi<'Candlestick'>,
  axis: () => TimeAxis,
  tpoStarts: () => ReadonlySet<number>,
): VolumePrimitive {
  let drawing: VolumeProfileDrawing | null = null
  let redraw: (() => void) | null = null
  const longest = new WeakMap<VolumeProfileShape, number>()
  const longestOf = (p: VolumeProfileShape) => {
    let v = longest.get(p)
    if (v === undefined) {
      v = Math.max(...p.volumes, 0)
      longest.set(p, v)
    }
    return v
  }
  const rowsOut = rowsReporter()
  const state = {
    drawn: 0,
    rows: [] as number[],
    pocs: 0,
    last: null as [number, number] | null,
    lines: [] as number[],
    lineTimes: [] as number[],
    width: 0,
    paintMs: 0,
  }

  const paint = (
    ctx: CanvasRenderingContext2D,
    bitmap: { width: number; height: number },
    hr: number,
    vr: number,
  ) => {
    const began = performance.now()
    state.drawn = 0
    state.pocs = 0
    state.last = null
    state.lines = []
    state.lineTimes = []
    state.width = bitmap.width / hr
    const at = barPixels(chart)
    if (!drawing?.visible || !at) {
      state.rows = rowsOut.report(new Set(), [])
      return
    }
    const candles = axis()
    const height = bitmap.height / vr
    const top = series.coordinateToPrice(0)
    const bottom = series.coordinateToPrice(height)
    if (top === null || bottom === null) return
    const view: PaneGeometry = {
      series,
      hr,
      vr,
      width: bitmap.width / hr,
      height,
      xOf: (t) => at.x0 + (positionOf(candles, t) ?? Number.NaN) * at.spacing,
    }
    const prices = pixelPricesOf(series, bitmap.height, vr)
    const share = drawing.side === 'right' ? BESIDE_SHARE : WIDTH_SHARE
    const fills: Rects = new Map()
    /** Una barra de `x0` a `x1` (px CSS) y de `y0` a `y1` (px del lienzo); nada si no tiene área. */
    const add = (color: string, x0: number, x1: number, y0: number, y1: number) => {
      const [left, right] = [Math.round(x0 * hr), Math.round(x1 * hr)]
      if (right > left && y1 > y0) addRect(fills, color, left, y0, right - left, y1 - y0)
    }
    const dashes: { x0: number; x1: number; y: number; h: number }[] = []
    /** Las líneas de periodo, en px del lienzo: su x y su ancho. */
    const lines: number[] = []
    const rows = new Set<number>()
    const { side } = drawing
    const starts = tpoStarts()
    const lastOne = drawing.profiles.at(-1)
    for (const p of drawing.profiles) {
      const xStart = view.xOf(p.start)
      // Hasta el final del run si lo corta: pegado al cierre de un periodo que acaba días después,
      // el último perfil quedaba fuera del lienzo (D1 de revisor-9).
      const xEnd = view.xOf(p.until)
      if (!(xEnd >= 0 && xStart <= view.width)) continue
      const max = longestOf(p)
      if (max <= 0) continue
      if (rowsInView(p, Number(bottom), Number(top))) rows.add(p.row)
      state.drawn++
      const detail = detailOf(xEnd - xStart)
      // VpA: si a su derecha empieza un perfil del TPO, acaba un hueco antes de ese borde, y la
      // línea de periodo va justo antes de él, tras el hueco.
      const brk = periodBreak(p.until, side, detail, starts)
      const end = volumeEnd(xEnd, brk)
      if (brk) {
        const lineWidth = Math.max(1, Math.round(PERIOD_LINE * hr))
        const x = Math.round(xEnd * hr) - lineWidth
        if (x + lineWidth > 0 && x < bitmap.width) {
          lines.push(x, lineWidth)
          state.lines.push(xEnd)
          state.lineTimes.push(p.until)
        }
      }
      const span = (k: number) =>
        barSpan(xStart, end, detail === 'poc' && k === p.poc ? 1 : p.volumes[k] / max, share, side)
      if (p === lastOne) state.last = span(p.poc)
      if (detail !== 'poc') {
        const yTop = Math.max(
          0,
          Math.floor((series.priceToCoordinate((p.base + p.rows) * p.row) ?? 0) * vr),
        )
        const yBottom = Math.min(
          prices.length - 1,
          Math.ceil((series.priceToCoordinate(p.base * p.row) ?? height) * vr),
        )
        const runs = pixelRows(prices, yTop, yBottom, p, (k) => p.volumes[k])
        for (let i = 0; i < runs.length; i += 3) {
          const [k, from, to] = [runs[i], runs[i + 1], runs[i + 2]]
          if (k === p.poc) continue
          const [x0, x1] = span(k)
          add(k >= p.val && k <= p.vah ? COLORS.vprofileVa : COLORS.vprofileOut, x0, x1, from, to)
        }
      }
      // La fila del POC, encima, con un alto mínimo; discontinua si el perfil está incompleto.
      const below = series.priceToCoordinate((p.base + p.poc) * p.row)
      const above = series.priceToCoordinate((p.base + p.poc + 1) * p.row)
      if (below === null || above === null) continue
      const h = Math.max(Math.round((below - above) * vr), Math.round(MIN_POC * vr))
      const y = Math.round(((above + below) / 2) * vr - h / 2)
      const [x0, x1] = span(p.poc)
      if (p.complete) add(COLORS.vprofilePoc, x0, x1, y, y + h)
      else dashes.push({ x0: Math.round(x0 * hr), x1: Math.round(x1 * hr), y, h })
    }
    state.pocs = addPocLines(drawing.pocs, COLORS.vprofilePoc, view, fills)
    ctx.fillStyle = COLORS.periodLine
    for (let i = 0; i < lines.length; i += 2) ctx.fillRect(lines[i], 0, lines[i + 1], bitmap.height)
    for (const color of LAYERS) {
      const list = fills.get(color)
      if (list) fillRects(ctx, color, list)
    }
    ctx.fillStyle = COLORS.vprofilePoc
    for (const d of dashes) fillDashed(ctx, d.x0, d.x1, d.y, d.h, hr)
    state.rows = rowsOut.report(rows, drawing.profiles)
    state.paintMs = performance.now() - began
  }

  const renderer = bitmapRenderer(paint)
  return {
    attached: ({ requestUpdate }) => {
      redraw = requestUpdate
    },
    detached: () => {
      redraw = null
    },
    paneViews: () => [{ renderer: () => renderer, zOrder: () => 'bottom' }],
    set: (next) => {
      drawing = next
      rowsOut.reset()
      redraw?.()
    },
    onRows: rowsOut.listen,
    state: () => ({
      profiles: drawing?.profiles.length ?? 0,
      side: drawing?.side ?? '',
      ...state,
    }),
  }
}
