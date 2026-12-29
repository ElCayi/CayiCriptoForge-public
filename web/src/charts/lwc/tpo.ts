// El TPO sobre el precio: un "primitive" de la serie de las velas, debajo de ellas, con su escala
// (también en log, que el ejemplo oficial de volume profile no lleva bien). Pinta lo que calcula el
// servidor (panel/tpo.py), sin contar nada: bloques arcoíris por orden temporal que pasan a letras
// al ampliar, el POC y los bordes de la Value Area en gris, las marcas de apertura y cierre y los
// POC prolongados (docs/panel.md, TPO).
//
// Pintura directa, sin cachés (medida en el informe de la ronda 3a y en el de su corrección): solo
// los perfiles a la vista, y de cada uno solo lo que cae en pantalla. En bloques, cada píxel de
// alto pinta la más larga de las filas que caen en él, con el precio de cada píxel calculado una
// vez por pintado (no un borde por fila: con la fila de 1 $ son miles); con celdas de menos de un
// píxel, cada píxel de ancho, una sola. Un perfil de pocos píxeles de ancho pinta solo su POC, y
// uno estrecho, sin las marcas de apertura y cierre. Así lo que se pinta no pasa de lo que ocupa en
// pantalla. Cada pintado junta primero lo que va a pintar (`Scene`) y lo pinta al final por capas,
// con los rectángulos de cada color de una vez. Todo va debajo de las velas salvo el IB, que se
// pinta encima, en otra capa, también encima de los niveles del grid (Ib-1).

import type { IChartApi, ISeriesApi, ISeriesPrimitive, Time } from 'lightweight-charts'
import { COLORS, TPO_INK, tpoColor } from '../../theme'
import type { TpoDrawing, TpoProfile } from '../index'
import { positionOf, type TimeAxis } from '../timeaxis'
import {
  type Cells,
  CLOSE_MARK,
  cellsOf,
  cellWidth,
  detailOf,
  FONT_SHARE,
  IB_BAR,
  IB_GUTTER,
  letterOf,
  MAX_FONT,
  OPEN_MARK,
  pixelRows,
  rowsInView,
  type SingleBand,
  showsLetters,
  singleBands,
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

/** Lo que mide una marca de apertura o cierre (un triángulo), en px CSS: de largo y de alto. */
const MARK = { length: 7, height: 10 }
/** Lo menos que mide de alto la banda del POC o de un borde de la VA, en px CSS: con filas finas
 *  y lejos, si no, no se vería. */
const MIN_BAND = 2

export interface TpoPrimitive extends ISeriesPrimitive<Time> {
  set(tpo: TpoDrawing | null): void
  onRows(cb: (rows: number[]) => void): void
  state(): {
    profiles: number
    share: number
    drawn: number
    letters: boolean
    rows: number[]
    pocs: number
    /** Cuántos IB y cuántas franjas de single prints y de colas se pintaron. */
    ibs: number
    /** Las barras del IB pintadas, en px del lienzo: x, y, ancho y alto, seguidos. */
    ibBars: number[]
    /** Por cada barra del IB, en su orden y en px del lienzo: el borde izquierdo de su perfil y la
     *  punta de su triángulo de apertura (null si no lleva), seguidos. */
    ibEdges: (number | null)[]
    singles: number
    tails: number
    paintMs: number
    slowestMs: number
  }
}

/** Cómo se pasa de tiempo y precio a píxeles en un pintado (PaneGeometry), con lo que necesita
 *  además el TPO. */
interface View extends PaneGeometry {
  /** El ancho del panel en px del lienzo. */
  canvasWidth: number
  /** Los precios del borde de arriba y del de abajo del panel. */
  top: number
  bottom: number
  /** El precio de cada píxel de alto del lienzo (pixelPricesOf), calculado la primera vez que se
   *  pide en el pintado. */
  pixelPrices(): Float64Array
}

/** Un px CSS de ancho, en px del lienzo, redondeado. */
const canvasX = (view: View, css: number) => Math.round(css * view.hr)

/** El borde de abajo de la fila `k` de `p` (el de arriba de la k − 1), en px CSS; null si la
 *  escala no puede ponerlo. */
const rowEdge = (view: View, p: TpoProfile, k: number) =>
  view.series.priceToCoordinate((p.base + k) * p.row)

/** Una letra de una celda: su centro, en px del lienzo, y su tamaño. */
interface Letter {
  text: string
  color: string
  x: number
  y: number
  size: number
}

/** Una banda gris (el POC o un borde de la VA) de lado a lado del periodo, en px del lienzo. */
interface Band {
  color: string
  x0: number
  x1: number
  y: number
  h: number
  dashed: boolean
}

/** Lo que se pinta en un pintado, juntado antes de pintarlo (paintScene). */
interface Scene {
  /** Lo de debajo de las celdas: las franjas de los single prints y de las colas. */
  under: Rects
  fills: Rects
  bands: Band[]
  letters: Letter[]
  /** Los triángulos de apertura (`dir` 1, apunta a la derecha) y de cierre (-1), por su punta. */
  marks: { x: number; y: number; dir: 1 | -1 }[]
  /** Lo de encima de las velas: las barras del IB (Ib-1), en su capa. */
  over: Rects
}

/** Dónde y cómo se pinta un perfil en un pintado. */
interface Layout {
  p: TpoProfile
  cells: Cells
  /** Dónde empieza su primera celda, en px CSS: su apertura, o tras el sitio del IB. */
  xs: number
  /** Su apertura, en px CSS: el triángulo de apertura, a su izquierda, también con el IB. */
  xOpen: number
  /** Su cierre, en px CSS. */
  xEnd: number
  /** El ancho de una celda, en px CSS. */
  cw: number
  /** Si va en letras; si no, en bloques. */
  letters: boolean
}

/** El color de cada franja de single prints o de cola. */
const BAND_COLORS: Record<SingleBand['kind'], string> = {
  single: COLORS.tpoSingle,
  sell: COLORS.tpoSellTail,
  buy: COLORS.tpoBuyTail,
}

/** El gris de la fila `k` de `p` si es la del POC o un borde de la VA; si no, null. */
const grayOf = (p: TpoProfile, k: number) =>
  k === p.poc ? COLORS.tpoPoc : k === p.val || k === p.vah ? COLORS.tpoVa : null

/** Cuántas celdas tiene la fila `k`. */
const rowLength = (cells: Cells, k: number) => cells.offsets[k + 1] - cells.offsets[k]

/** El TPO de `series` (las velas de `chart`), en el eje de velas que dé `axis`. */
export function tpoPrimitive(
  chart: IChartApi,
  series: ISeriesApi<'Candlestick'>,
  axis: () => TimeAxis,
): TpoPrimitive {
  let tpo: TpoDrawing | null = null
  let redraw: (() => void) | null = null
  // Las celdas de un perfil se arman la primera vez que se pinta y valen mientras sea el mismo.
  const cells = new WeakMap<TpoProfile, Cells>()
  const cellsFor = (p: TpoProfile) => {
    let c = cells.get(p)
    if (!c) {
      c = cellsOf(p)
      cells.set(p, c)
    }
    return c
  }
  const rowsOut = rowsReporter()
  /** Las barras del IB del último pintado, que pinta la capa de encima de las velas. */
  let over: Rects = new Map()
  const state = {
    drawn: 0,
    letters: false,
    rows: [] as number[],
    pocs: 0,
    ibs: 0,
    ibBars: [] as number[],
    ibEdges: [] as (number | null)[],
    singles: 0,
    tails: 0,
    paintMs: 0,
    slowestMs: 0,
  }

  const paint = (
    ctx: CanvasRenderingContext2D,
    bitmap: { width: number; height: number },
    hr: number,
    vr: number,
  ) => {
    const began = performance.now()
    state.drawn = 0
    state.letters = false
    state.pocs = 0
    state.ibs = 0
    state.ibBars = []
    state.ibEdges = []
    over = new Map()
    state.singles = 0
    state.tails = 0
    const at = barPixels(chart)
    if (!tpo?.visible || !at) {
      state.rows = rowsOut.report(new Set(), [])
      return
    }
    const candles = axis()
    const height = bitmap.height / vr
    const top = series.coordinateToPrice(0)
    const bottom = series.coordinateToPrice(height)
    if (top === null || bottom === null) return
    let prices: Float64Array | null = null
    const view: View = {
      series,
      hr,
      vr,
      width: bitmap.width / hr,
      height,
      canvasWidth: bitmap.width,
      top: Number(top),
      bottom: Number(bottom),
      xOf: (t) => at.x0 + (positionOf(candles, t) ?? Number.NaN) * at.spacing,
      pixelPrices: () => {
        prices ??= pixelPricesOf(series, bitmap.height, vr)
        return prices
      },
    }
    const scene: Scene = {
      under: new Map(),
      fills: new Map(),
      bands: [],
      letters: [],
      marks: [],
      over: new Map(),
    }
    const rows = new Set<number>()
    for (const p of tpo.profiles) {
      const xStart = view.xOf(p.start)
      // Hasta el final del run si lo corta, como el de volumen: su parte (el 85 o el 55 %) es de lo
      // que dura de verdad.
      const xEnd = view.xOf(p.until)
      if (!(xEnd >= 0 && xStart <= view.width)) continue
      const pocTop = rowEdge(view, p, p.poc + 1)
      const pocBottom = rowEdge(view, p, p.poc)
      if (pocTop === null || pocBottom === null) continue
      if (rowsInView(p, view.bottom, view.top)) rows.add(p.row)
      state.drawn++
      const detail = detailOf(xEnd - xStart)
      if (detail === 'poc') {
        addGrayBand(p, p.poc, xStart, xEnd, view, scene)
        continue
      }
      const c = cellsFor(p)
      // Con el IB encendido, los perfiles de día le dejan su sitio a la izquierda, y el triángulo
      // de apertura se aparta media barra, que va encima.
      const gutter = tpo.ib && tpo.days && detail === 'all' ? IB_GUTTER : 0
      const cw = cellWidth(xEnd - xStart - gutter, c.longest, tpo.width)
      const layout: Layout = {
        p,
        cells: c,
        xs: xStart + gutter,
        xOpen: xStart - (gutter && p.ib ? IB_BAR / 2 : 0),
        xEnd,
        cw,
        // La altura de la fila del POC vale por la de todas: en LOG cambian poco en un perfil.
        letters: showsLetters(p.slots, Math.abs(pocBottom - pocTop), cw),
      }
      state.letters ||= layout.letters
      for (const band of singleBands(p, tpo.singles, tpo.tails)) {
        if (addSingleBand(layout, band, view, scene))
          state[band.kind === 'single' ? 'singles' : 'tails']++
      }
      const ib = gutter && p.ib && addIb(p, p.ib, xStart, view, scene)
      if (ib) state.ibs++
      if (layout.letters) drawLetterRows(layout, view, scene)
      else drawBlockRows(layout, view, scene)
      drawGrayRows(layout, view, scene)
      const open =
        !layout.letters && detail === 'all' ? addOpenCloseMarks(layout, view, scene) : null
      if (ib) state.ibEdges.push(canvasX(view, xStart), open)
    }
    state.pocs = addPocLines(tpo.pocs, COLORS.tpoPoc, view, scene.fills)
    paintScene(ctx, scene, hr, vr)
    over = scene.over
    state.ibBars = scene.over.get(COLORS.tpoIb) ?? []
    state.rows = rowsOut.report(rows, tpo.profiles)
    state.paintMs = performance.now() - began
    state.slowestMs = Math.max(state.slowestMs, state.paintMs)
  }

  const renderer = bitmapRenderer(paint)
  // Encima de las velas: lo que juntó el pintado de debajo, en el mismo dibujo del panel.
  const overRenderer = bitmapRenderer((ctx) => {
    for (const [color, list] of over) fillRects(ctx, color, list)
  })
  return {
    attached: ({ requestUpdate }) => {
      redraw = requestUpdate
    },
    detached: () => {
      redraw = null
    },
    paneViews: () => [
      { renderer: () => renderer, zOrder: () => 'bottom' },
      { renderer: () => overRenderer, zOrder: () => 'normal' },
    ],
    set: (next) => {
      tpo = next
      state.slowestMs = 0
      rowsOut.reset()
      redraw?.()
    },
    onRows: rowsOut.listen,
    state: () => ({ profiles: tpo?.profiles.length ?? 0, share: tpo?.width ?? 0, ...state }),
  }
}

/** Una franja de single prints o de cola, detrás de sus celdas: de la apertura del perfil (tras el
 *  sitio del IB) al final de su fila más larga, en sus filas, de un píxel de alto como mínimo. Da
 *  si cae en pantalla. */
function addSingleBand(l: Layout, band: SingleBand, view: View, scene: Scene): boolean {
  const span = rowsSpan(view, l.p, band.low, band.high, 1)
  if (!span) return false
  const x0 = canvasX(view, l.xs)
  const x1 = canvasX(view, l.xs + l.cells.longest * l.cw)
  if (x1 <= x0) return false
  addRect(scene.under, BAND_COLORS[band.kind], x0, span.y, x1 - x0, span.h)
  return true
}

/** La barra del IB de `p` (sus filas `ib`, de abajo arriba), centrada en el borde izquierdo del
 *  perfil, que abre en `x` (px CSS). Da si cae en pantalla. */
function addIb(p: TpoProfile, ib: [number, number], x: number, view: View, scene: Scene) {
  const span = rowsSpan(view, p, ib[0], ib[1], Math.round(MIN_BAND * view.vr))
  if (!span) return false
  const x0 = canvasX(view, x - IB_BAR / 2)
  addRect(scene.over, COLORS.tpoIb, x0, span.y, canvasX(view, x + IB_BAR / 2) - x0, span.h)
  return true
}

/** Dónde caen las filas `low` a `high` de `p`, en px del lienzo: el borde de arriba y el alto, de
 *  `minH` como poco. Null si la escala no pone alguno de sus bordes o caen fuera de la pantalla,
 *  por arriba o por abajo. */
function rowsSpan(view: View, p: TpoProfile, low: number, high: number, minH: number) {
  const top = rowEdge(view, p, high + 1)
  const bottom = rowEdge(view, p, low)
  if (top === null || bottom === null) return null
  const y = Math.round(top * view.vr)
  const h = Math.max(Math.round(bottom * view.vr) - y, minH)
  return y + h < 0 || y > view.height * view.vr ? null : { y, h }
}

/** Las filas a la vista de un perfil en letras que no van en gris, cada una entre sus bordes.
 *  Con letras, las filas miden 9 px o más: caben pocas en pantalla. */
function drawLetterRows(l: Layout, view: View, scene: Scene) {
  const { p } = l
  const kLow = Math.max(0, Math.floor(view.bottom / p.row) - p.base)
  const kHigh = Math.min(p.rows - 1, Math.floor(view.top / p.row) - p.base)
  for (let k = kLow; k <= kHigh; k++) {
    if (grayOf(p, k)) continue
    const below = rowEdge(view, p, k)
    const above = rowEdge(view, p, k + 1)
    if (below === null || above === null) continue
    const y = Math.round(above * view.vr)
    drawRowCells(l, k, y, Math.round(below * view.vr) - y, null, view, scene)
  }
}

/** Las filas a la vista de un perfil en bloques que no van en gris: cada píxel de alto pinta la
 *  más larga de las filas que caen en él (con filas de más de un píxel, la suya; `pixelRows`). */
function drawBlockRows(l: Layout, view: View, scene: Scene) {
  const { p, cells } = l
  const top = rowEdge(view, p, p.rows)
  const bottom = rowEdge(view, p, 0)
  if (top === null || bottom === null) return
  const prices = view.pixelPrices()
  const yTop = Math.max(0, Math.floor(top * view.vr))
  const yBottom = Math.min(prices.length - 1, Math.ceil(bottom * view.vr))
  const runs = pixelRows(prices, yTop, yBottom, p, (k) => rowLength(cells, k))
  for (let i = 0; i < runs.length; i += 3) {
    const [k, from, to] = [runs[i], runs[i + 1], runs[i + 2]]
    if (!grayOf(p, k)) drawRowCells(l, k, from, to - from, null, view, scene)
  }
}

/** El POC y los bordes de la VA de un perfil: una banda gris de lado a lado del periodo y, con
 *  letras, sus celdas en gris encima. */
function drawGrayRows(l: Layout, view: View, scene: Scene) {
  const { p } = l
  for (const k of new Set([p.val, p.vah, p.poc])) {
    const row = addGrayBand(p, k, l.xs, l.xEnd, view, scene)
    if (row && l.letters) drawRowCells(l, k, row.y, row.h, grayOf(p, k), view, scene)
  }
}

/** La banda gris de la fila `k` de `p` (su POC o un borde de su VA), de `x0` a `x1` en px CSS.
 *  Da dónde cae la fila en px del lienzo (su borde de arriba y su alto), o null si la escala no
 *  la pone. */
function addGrayBand(p: TpoProfile, k: number, x0: number, x1: number, view: View, scene: Scene) {
  const { vr } = view
  const below = rowEdge(view, p, k)
  const above = rowEdge(view, p, k + 1)
  if (below === null || above === null) return null
  const y0 = Math.round(above * vr)
  const rowHeight = Math.round(below * vr) - y0
  const h = Math.max(rowHeight, Math.round(MIN_BAND * vr))
  scene.bands.push({
    color: grayOf(p, k)!,
    x0: canvasX(view, x0),
    x1: canvasX(view, x1),
    y: Math.round(((above + below) / 2) * vr - h / 2),
    h,
    dashed: !p.complete,
  })
  return { y: y0, h: rowHeight }
}

/** Los triángulos de apertura (a la izquierda del perfil) y de cierre (al final de su fila), en
 *  bloques: con letras, lo dicen la O y el #. Da la punta del de apertura, en px del lienzo (null
 *  si no se pinta). */
function addOpenCloseMarks(l: Layout, view: View, scene: Scene): number | null {
  const { p } = l
  const { hr, vr } = view
  const mid = (k: number) => {
    const [below, above] = [rowEdge(view, p, k), rowEdge(view, p, k + 1)]
    return below === null || above === null ? null : ((below + above) / 2) * vr
  }
  const open = mid(p.openRow)
  const close = mid(p.closeRow)
  const tip = canvasX(view, l.xOpen) - Math.round(hr)
  if (open !== null) scene.marks.push({ x: tip, y: open, dir: 1 })
  if (close !== null) {
    const x = canvasX(view, l.xs + rowLength(l.cells, p.closeRow) * l.cw) + Math.round(hr)
    scene.marks.push({ x, y: close, dir: -1 })
  }
  return open === null ? null : tip
}

/** Las celdas de la fila `k`, de `y` a `y + h` en px del lienzo, en su color de tramo o en `gray`. */
function drawRowCells(
  l: Layout,
  k: number,
  y: number,
  h: number,
  gray: string | null,
  view: View,
  scene: Scene,
) {
  if (!l.letters && l.cw * view.hr < 1) drawThinCells(l, k, y, h, gray, view, scene)
  else drawWideCells(l, k, y, h, gray, view, scene)
}

/** Celdas de menos de un píxel de ancho: cada píxel, la celda que cae en su centro, y los píxeles
 *  seguidos del mismo color, en un solo rectángulo. */
function drawThinCells(
  l: Layout,
  k: number,
  y: number,
  h: number,
  gray: string | null,
  view: View,
  scene: Scene,
) {
  const { p, cells, xs, cw } = l
  const n = rowLength(cells, k)
  const offset = cells.offsets[k]
  const end = Math.min(canvasX(view, xs + n * cw), view.canvasWidth)
  let run = Math.max(canvasX(view, xs), 0)
  let color = ''
  for (let px = run; px <= end; px++) {
    const j = Math.min(n - 1, Math.max(0, Math.floor(((px + 0.5) / view.hr - xs) / cw)))
    // Un color vacío tras el último píxel cierra el último tramo.
    const next = px === end ? '' : (gray ?? tpoColor(cells.slots[offset + j], p.slots))
    if (next === color) continue
    if (color) addRect(scene.fills, color, run, y, px - run, h)
    color = next
    run = px
  }
}

/** Celdas de un píxel o más: un rectángulo cada una y, con letras, un píxel de hueco a la derecha
 *  y abajo y su letra (la O en la apertura y el # en el cierre). */
function drawWideCells(
  l: Layout,
  k: number,
  y: number,
  h: number,
  gray: string | null,
  view: View,
  scene: Scene,
) {
  const { p, cells, xs, cw } = l
  const { hr, vr } = view
  const n = rowLength(cells, k)
  const offset = cells.offsets[k]
  const firstSlot = p.marks.slot[0]
  const lastSlot = p.marks.slot[p.marks.slot.length - 1]
  for (let j = 0; j < n; j++) {
    const left = canvasX(view, xs + j * cw)
    const right = canvasX(view, xs + (j + 1) * cw)
    if (right <= left || right < 0 || left > view.canvasWidth) continue
    const slot = cells.slots[offset + j]
    const color = gray ?? tpoColor(slot, p.slots)
    if (!l.letters) {
      addRect(scene.fills, color, left, y, right - left, h)
      continue
    }
    const gap = Math.round(hr)
    addRect(scene.fills, color, left, y, right - left - gap, h - Math.round(vr))
    let text = letterOf(slot)
    if (k === p.openRow && slot === firstSlot) text = OPEN_MARK
    if (k === p.closeRow && slot === lastSlot) text = CLOSE_MARK
    scene.letters.push({
      text,
      // Sobre el gris, negra: contrast.test.mjs lo mide.
      color: gray ? '#000000' : (TPO_INK[color] ?? '#000000'),
      x: (left + right - gap) / 2,
      y: y + (h - Math.round(vr)) / 2,
      size: Math.min(Math.floor((h / vr) * FONT_SHARE), MAX_FONT) * vr,
    })
  }
}

/** Pinta `scene` por capas, debajo de las velas: las franjas de los single prints y las colas, los
 *  bloques, las bandas grises, las celdas grises (encima de los bloques de los perfiles vecinos),
 *  las letras y las marcas. El IB (`over`), no: va encima de las velas, en su capa. */
function paintScene(ctx: CanvasRenderingContext2D, scene: Scene, hr: number, vr: number) {
  for (const [color, list] of scene.under) fillRects(ctx, color, list)
  for (const [color, list] of scene.fills) {
    if (color === COLORS.tpoPoc || color === COLORS.tpoVa) continue
    fillRects(ctx, color, list)
  }
  for (const b of scene.bands) {
    ctx.fillStyle = b.color
    if (b.dashed) fillDashed(ctx, b.x0, b.x1, b.y, b.h, hr)
    else ctx.fillRect(b.x0, b.y, b.x1 - b.x0, b.h)
  }
  for (const color of [COLORS.tpoVa, COLORS.tpoPoc]) {
    const list = scene.fills.get(color)
    if (list) fillRects(ctx, color, list)
  }
  if (scene.letters.length) {
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    let font = 0
    for (const l of scene.letters) {
      // Cambiar la fuente es caro: solo cuando cambia el tamaño.
      if (l.size !== font) {
        font = l.size
        ctx.font = `${font}px ui-monospace, monospace`
      }
      ctx.fillStyle = l.color
      ctx.fillText(l.text, l.x, l.y)
    }
  }
  ctx.fillStyle = COLORS.tpoMark
  const [length, half] = [MARK.length * hr, (MARK.height / 2) * vr]
  for (const m of scene.marks) {
    ctx.beginPath()
    ctx.moveTo(m.x, m.y)
    ctx.lineTo(m.x - m.dir * length, m.y - half)
    ctx.lineTo(m.x - m.dir * length, m.y + half)
    ctx.closePath()
    ctx.fill()
  }
}
